"""Black-box acceptance and regression tests for the Flask web UI and operator health."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, time, timedelta, timezone
from html.parser import HTMLParser
from io import StringIO
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask

from study_room_libcal import AvailabilitySnapshot, Room, Slot
from study_room_sniper import create_app
from study_room_sniper.availability.reader import LiveAvailabilityReader
from study_room_sniper.campus_time import CAMPUS_ZONE
from study_room_sniper.cycles import run_fixture_cycle, run_live_cycle
from study_room_sniper.db import DEFAULT_DB_PATH, Repository, database_path, transaction
from study_room_sniper.web import WatchLimitReached, _parse_hhmm_time, create_web_blueprint


class _CsrfFormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.csrf_tokens: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("name") == "csrf_token":
            self.csrf_tokens.append(attr_map.get("value", ""))


def _extract_csrf(html: str) -> str:
    parser = _CsrfFormParser()
    parser.feed(html)
    if not parser.csrf_tokens:
        raise AssertionError("No csrf_token hidden input found in HTML")
    return parser.csrf_tokens[0]


class _ScriptedScraper:
    def __init__(self, snapshot: AvailabilitySnapshot) -> None:
        self.snapshot = snapshot

    def poll_live(self, *, target_dates):
        return self.snapshot, ()

    def confirm_slots_live(self, candidates, *, rooms):
        return set(candidates)


class _MinimalFourMethodWatchRepo:
    """Minimal test double implementing ONLY the 4-method WatchRepository protocol."""

    def __init__(self) -> None:
        self._students: dict[str, dict[str, object]] = {}
        self._watches: list[dict[str, object]] = []
        self._next_student_id = 1
        self._next_watch_id = 1

    def get_or_create_student(self, netid: str, email: str) -> dict[str, object]:
        if netid not in self._students:
            self._students[netid] = {
                "id": self._next_student_id,
                "netid": netid,
                "email": email,
            }
            self._next_student_id += 1
        return self._students[netid]

    def list_watches(self, student_id: int) -> list[dict[str, object]]:
        return [w for w in self._watches if w["student_id"] == student_id]

    def create_watch(
        self,
        student_id: int,
        target_date: str,
        start_time: str,
        end_time: str,
        min_group_size: int,
    ) -> dict[str, object]:
        active = [w for w in self._watches if w["student_id"] == student_id and w["status"] == "active"]
        if len(active) >= 5:
            raise WatchLimitReached("limit reached")
        watch = {
            "id": self._next_watch_id,
            "student_id": student_id,
            "target_date": target_date,
            "start_time": start_time,
            "end_time": end_time,
            "min_group_size": min_group_size,
            "status": "active",
        }
        self._next_watch_id += 1
        self._watches.append(watch)
        return watch

    def cancel_watch(self, student_id: int, watch_id: int) -> bool:
        for watch in self._watches:
            if watch["id"] == watch_id and watch["student_id"] == student_id and watch["status"] == "active":
                watch["status"] = "cancelled"
                return True
        return False


class WebAppTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "web-test.sqlite3"
        self.app = create_app({"TESTING": True, "DATABASE": str(self.db_path)})
        self.client = self.app.test_client()
        self.repo: Repository = self.app.extensions["db"]
        self.today = datetime.now(CAMPUS_ZONE).date()
        self.tomorrow = self.today + timedelta(days=1)

    def _sign_in_student(self, client, netid: str, email: str, *, next_url: str | None = None):
        get_path = "/demo/sign-in" if next_url is None else f"/demo/sign-in?next={next_url}"
        page = client.get(get_path)
        self.assertEqual(page.status_code, 200)
        csrf = _extract_csrf(page.get_data(as_text=True))
        data = {"csrf_token": csrf, "netid": netid, "email": email}
        post_path = "/demo/sign-in" if next_url is None else f"/demo/sign-in?next={next_url}"
        return client.post(post_path, data=data, follow_redirects=False)

    def _sign_in_operator(self, client):
        page = client.get("/demo/sign-in")
        csrf = _extract_csrf(page.get_data(as_text=True))
        return client.post("/demo/operator", data={"csrf_token": csrf}, follow_redirects=False)

    def _seed_live_snapshot_and_claim(self) -> tuple[dict[str, object], dict[str, object]]:
        student_a = self.repo.get_or_create_student("alice123", "alice123@utdallas.edu")
        student_b = self.repo.get_or_create_student("bob456", "bob456@utdallas.edu")
        watch_a = self.repo.create_watch(
            student_a["id"], self.tomorrow.isoformat(), "14:00", "15:00", 4
        )
        watch_b = self.repo.create_watch(
            student_b["id"], self.tomorrow.isoformat(), "16:00", "17:00", 8
        )

        observed = datetime.now(timezone.utc)
        rooms = (
            Room(25197, "Bluebonnet (MC 3.618)", 6, 3972, 6673, "https://libcal.utdallas.edu/space/25197"),
            Room(25196, "Smart Austin Room (MC 3.232)", 10, 4255, 7112, "https://libcal.utdallas.edu/space/25196"),
            Room(140582, "Mindfulness (MC 2.518)", 2, 16674, 35207, "https://libcal.utdallas.edu/space/140582"),
        )
        slots = (
            Slot(
                25197,
                "Bluebonnet (MC 3.618)",
                6,
                datetime.combine(self.tomorrow, time(14, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(14, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/25197",
            ),
            Slot(
                25196,
                "Smart Austin Room (MC 3.232)",
                10,
                datetime.combine(self.tomorrow, time(16, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(16, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/25196",
            ),
            Slot(
                140582,
                "Mindfulness (MC 2.518)",
                2,
                datetime.combine(self.tomorrow, time(11, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(11, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/140582",
            ),
        )
        scraper = _ScriptedScraper(AvailabilitySnapshot(observed, rooms, slots))
        run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 3),)))
        return watch_a, watch_b

    def test_signed_out_redirects_and_safe_next_validation(self) -> None:
        for path in ("/watches", "/watches/new", "/availability", "/watches/1/cancel"):
            with self.subTest(path=path):
                resp = self.client.get(path, follow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/demo/sign-in?next=", resp.headers["Location"])

        # Valid relative next path redirects after sign-in
        c_ok = self.app.test_client()
        ok_resp = self._sign_in_student(
            c_ok, "stu1", "stu1@utdallas.edu", next_url="/availability%3Fmin_group_size%3D4"
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertEqual(ok_resp.headers["Location"], "/availability?min_group_size=4")

        # Unsafe next values MUST be rejected and fall back to /watches
        unsafe_nexts = [
            "//evil.com/phish",
            "https://evil.com/phish",
            "http://evil.com/phish",
            "\\\\evil.com\\share",
            "/watches\\evil",
            "/watches\nSet-Cookie: a=1",
            "/watches\r\nLocation: https://evil.com",
            "/watches\x00",
            "/watches\x7f",
            "relative-without-slash",
        ]
        for bad_next in unsafe_nexts:
            with self.subTest(bad_next=repr(bad_next)):
                c = self.app.test_client()
                page = c.get("/demo/sign-in")
                csrf = _extract_csrf(page.get_data(as_text=True))
                resp = c.post(
                    "/demo/sign-in",
                    data={
                        "csrf_token": csrf,
                        "netid": "stu1",
                        "email": "stu1@utdallas.edu",
                        "next": bad_next,
                    },
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp.headers["Location"], "/watches")

    def test_student_ownership_isolation_and_claimed_matches_on_watches(self) -> None:
        watch_a, watch_b = self._seed_live_snapshot_and_claim()

        client_a = self.app.test_client()
        self._sign_in_student(client_a, "alice123", "alice123@utdallas.edu")

        watches_resp = client_a.get("/watches")
        self.assertEqual(watches_resp.status_code, 200)
        body_a = watches_resp.get_data(as_text=True)

        # Student A sees her watch and her claimed match + booking link, NOT Student B's
        self.assertIn("14:00", body_a)
        self.assertIn("Bluebonnet (MC 3.618)", body_a)
        self.assertIn("https://libcal.utdallas.edu/space/25197", body_a)
        self.assertIn("6 seats", body_a)
        self.assertIn("Live confirmation", body_a)
        self.assertNotIn("Smart Austin Room (MC 3.232)", body_a)
        self.assertNotIn("https://libcal.utdallas.edu/space/25196", body_a)
        self.assertNotIn("16:00", body_a)
        summary = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", body_a))
        self.assertIn("1 active watch · 1 with open rooms", summary)

        # Student A cannot view or cancel Student B's watch
        self.assertEqual(client_a.get(f"/watches/{watch_b['id']}/cancel").status_code, 404)
        csrf_a = _extract_csrf(body_a)
        cancel_attempt = client_a.post(
            f"/watches/{watch_b['id']}/cancel",
            data={"csrf_token": csrf_a},
            follow_redirects=True,
        )
        self.assertEqual(cancel_attempt.status_code, 200)
        self.assertIn("not found in your list", cancel_attempt.get_data(as_text=True))

        # Verify Student B's watch is still active in DB
        client_b = self.app.test_client()
        self._sign_in_student(client_b, "bob456", "bob456@utdallas.edu")
        body_b = client_b.get("/watches").get_data(as_text=True)
        self.assertIn("Smart Austin Room (MC 3.232)", body_b)
        self.assertIn("Active", body_b)

        # Student A CAN cancel her own watch
        own_cancel_page = client_a.get(f"/watches/{watch_a['id']}/cancel")
        self.assertEqual(own_cancel_page.status_code, 200)
        own_csrf = _extract_csrf(own_cancel_page.get_data(as_text=True))
        own_cancelled = client_a.post(
            f"/watches/{watch_a['id']}/cancel",
            data={"csrf_token": own_csrf},
            follow_redirects=True,
        )
        self.assertEqual(own_cancelled.status_code, 200)
        self.assertIn("Cancelled", own_cancelled.get_data(as_text=True))

    def test_stale_session_from_another_database_is_signed_out(self) -> None:
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        bob = self.repo.get_or_create_student("bob456", "bob456@utdallas.edu")

        # A cookie whose id is missing from the current database.
        with self.client.session_transaction() as sess:
            sess["student_id"] = 9999
        resp = self.client.get("/watches", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/demo/sign-in", resp.headers["Location"])

        # A cookie whose id now belongs to a different student.
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        with self.client.session_transaction() as sess:
            sess["student_id"] = int(bob["id"])
        resp = self.client.get("/watches", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as sess:
            self.assertNotIn("student_id", sess)

    def test_five_watch_cap_enforced(self) -> None:
        self._sign_in_student(self.client, "capstu", "capstu@utdallas.edu")
        form_page = self.client.get("/watches/new")
        csrf = _extract_csrf(form_page.get_data(as_text=True))

        for i in range(5):
            resp = self.client.post(
                "/watches/new",
                data={
                    "csrf_token": csrf,
                    "target_date": self.tomorrow.isoformat(),
                    "start_time": f"{10 + i:02d}:00",
                    "end_time": f"{11 + i:02d}:00",
                    "min_group_size": "2",
                },
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

        sixth = self.client.post(
            "/watches/new",
            data={
                "csrf_token": csrf,
                "target_date": self.tomorrow.isoformat(),
                "start_time": "16:00",
                "end_time": "17:00",
                "min_group_size": "2",
            },
            follow_redirects=False,
        )
        self.assertEqual(sixth.status_code, 409)
        self.assertIn("five Active watches", sixth.get_data(as_text=True))

    def test_minimal_four_method_watch_repository_double_compatibility(self) -> None:
        minimal_app = Flask(__name__)
        minimal_app.config.update(TESTING=True, SECRET_KEY="test-secret")
        minimal_repo = _MinimalFourMethodWatchRepo()
        minimal_app.register_blueprint(create_web_blueprint(minimal_repo))
        client = minimal_app.test_client()

        sign_in_resp = self._sign_in_student(client, "minstu", "minstu@utdallas.edu")
        self.assertEqual(sign_in_resp.status_code, 302)

        # /watches, /watches/new, and /availability must all render 200 without AttributeError
        watches_resp = client.get("/watches")
        self.assertEqual(watches_resp.status_code, 200)
        new_resp = client.get("/watches/new")
        self.assertEqual(new_resp.status_code, 200)
        avail_resp = client.get("/availability")
        self.assertEqual(avail_resp.status_code, 200)

        csrf = _extract_csrf(new_resp.get_data(as_text=True))
        created = client.post(
            "/watches/new",
            data={
                "csrf_token": csrf,
                "target_date": self.tomorrow.isoformat(),
                "start_time": "13:00",
                "end_time": "14:00",
                "min_group_size": "4",
            },
            follow_redirects=True,
        )
        self.assertEqual(created.status_code, 200)
        self.assertIn("13:00", created.get_data(as_text=True))

        # Cancel via the 4-method double
        cancel_page = client.get("/watches/1/cancel")
        self.assertEqual(cancel_page.status_code, 200)
        cancel_csrf = _extract_csrf(cancel_page.get_data(as_text=True))
        cancelled = client.post(
            "/watches/1/cancel",
            data={"csrf_token": cancel_csrf},
            follow_redirects=True,
        )
        self.assertEqual(cancelled.status_code, 200)
        self.assertIn("Cancelled", cancelled.get_data(as_text=True))

    def test_input_sanitization_rejects_huge_group_size_and_bad_queries_without_500(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")

        form_page = self.client.get("/watches/new")
        csrf = _extract_csrf(form_page.get_data(as_text=True))

        for bad_size in ("0", "-1", "abc", str(2**63), "9" * 30):
            with self.subTest(bad_size=bad_size):
                resp = self.client.post(
                    "/watches/new",
                    data={
                        "csrf_token": csrf,
                        "target_date": self.tomorrow.isoformat(),
                        "start_time": "10:00",
                        "end_time": "11:00",
                        "min_group_size": bad_size,
                    },
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 400)

        # Bad query parameters on /watches/new and /availability never 500
        for bad_qs in (
            "?target_date=not-a-date&start_time=99:99&end_time=bad&min_group_size=0",
            f"?target_date=2099-01-01&min_group_size={2**63}",
            "?min_group_size=-5",
        ):
            with self.subTest(bad_qs=bad_qs):
                self.assertEqual(self.client.get(f"/watches/new{bad_qs}").status_code, 200)
                self.assertEqual(self.client.get(f"/availability{bad_qs}").status_code, 200)

    def test_watches_new_prefill_capacity_tiers_and_already_free_preview(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")

        resp = self.client.get(
            f"/watches/new?target_date={self.tomorrow.isoformat()}&start_time=14:00&end_time=15:00&min_group_size=4"
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Prefilled values & capacity tiers
        self.assertIn(f'value="{self.tomorrow.isoformat()}"', html)
        self.assertIn('value="14:00"', html)
        self.assertIn('value="15:00"', html)
        self.assertIn('value="4"', html)
        self.assertIn("3 active rooms support 2, 6, 10 seats", html)

        # Preview shows matching already-free Bluebonnet slot, excludes Mindfulness (cap 2) and Smart Austin (16:00)
        self.assertIn("Matching slots from the last check", html)
        self.assertIn("Live LibCal", html)
        self.assertIn("Bluebonnet (MC 3.618)", html)
        self.assertIn("https://libcal.utdallas.edu/space/25197", html)
        self.assertNotIn("Mindfulness (MC 2.518)", html)
        self.assertNotIn("Smart Austin Room (MC 3.232)", html)

    def test_availability_page_navigation_banner_filters_and_watch_window_link(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")

        resp = self.client.get(f"/availability?target_date={self.tomorrow.isoformat()}&min_group_size=6")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Nav link & updated prototype banner in base.html
        self.assertIn('href="/availability">Room availability</a>', html)
        self.assertIn("The app reads public LibCal availability.", html)
        self.assertIn("America/Chicago", html)
        self.assertIn("Live LibCal", html)

        # Active rooms list includes all 3 rooms, while filtered free slots exclude Mindfulness (cap 2)
        self.assertIn("Listed active rooms (3)", html)
        self.assertIn("Upcoming free slots (2)", html)
        self.assertIn("Bluebonnet (MC 3.618)", html)
        self.assertIn("Smart Austin Room (MC 3.232)", html)
        self.assertIn("https://libcal.utdallas.edu/space/25197", html)
        self.assertIn("https://libcal.utdallas.edu/space/25196", html)
        self.assertIn("Watch this window", html)
        self.assertIn("start_time=14:00", html)
        self.assertIn("end_time=14:30", html)

    def test_availability_filters_and_dates_use_the_same_read(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        with (
            patch.object(
                self.repo, "list_latest_available_slots", wraps=self.repo.list_latest_available_slots,
            ) as list_slots,
            patch.object(self.repo, "list_rooms", side_effect=AssertionError("Rooms must use the same snapshot")),
        ):
            response = self.client.get(
                "/availability",
                query_string={"target_date": self.tomorrow.isoformat(), "min_group_size": 6},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Upcoming free slots (2)", response.get_data(as_text=True))
        list_slots.assert_called_once_with(include_rooms=True)

    def test_availability_revision_is_authenticated_and_reads_metadata_only(self) -> None:
        path = "/availability/revision"
        self.assertEqual(self.client.get(path).status_code, 401)
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        with (
            patch.object(self.repo, "list_latest_available_slots", side_effect=AssertionError),
            patch.object(self.repo, "list_rooms", side_effect=AssertionError),
        ):
            empty = self.client.get(path)
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.headers["Cache-Control"], "private, no-store")
            self.assertEqual(empty.json["revision"], "")
            self.assertFalse(empty.json["is_live"])

            run_fixture_cycle(self.repo)
            fixture = self.client.get(path).json
            self.assertTrue(fixture["revision"])
            self.assertFalse(fixture["is_live"])

            self._seed_live_snapshot_and_claim()
            live = self.client.get(path).json
            self.assertNotEqual(live["revision"], fixture["revision"])
            self.assertTrue(live["is_live"])
            self.assertEqual(self.client.get(path).json["revision"], live["revision"])

    def test_availability_version_covers_dallas_midnight_and_unfiltered_slot_expiry(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        before = datetime.combine(self.today, time(23, 59, 59), CAMPUS_ZONE)
        after = datetime.combine(self.tomorrow, time(), CAMPUS_ZONE)
        earliest_slot = datetime.combine(self.tomorrow, time(11), CAMPUS_ZONE)
        with patch("study_room_sniper.web.datetime", wraps=datetime) as clock:
            clock.now.return_value = before
            html = self.client.get("/availability?min_group_size=6").get_data(as_text=True)
            before_midnight = self.client.get("/availability/revision").json
            clock.now.return_value = after
            after_midnight = self.client.get("/availability/revision").json

        self.assertIn("Upcoming free slots (2)", html)
        self.assertIn(f'data-revision="{before_midnight["revision"]}"', html)
        self.assertIn(f'data-next-slot-start="{earliest_slot.timestamp()}"', html)
        self.assertIn(f'data-campus-date="{self.today.isoformat()}"', html)
        self.assertEqual(before_midnight["revision"], after_midnight["revision"])
        self.assertEqual(after_midnight["campus_date"], self.tomorrow.isoformat())
        self.assertEqual(after_midnight["now"], after.timestamp())

    def test_identical_availability_checks_offer_fresh_time_with_the_same_content_version(self) -> None:
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        self._seed_live_snapshot_and_claim()
        first = self.client.get("/availability/revision").json
        self._seed_live_snapshot_and_claim()
        second = self.client.get("/availability/revision").json
        html = self.client.get("/availability").get_data(as_text=True)

        self.assertNotEqual(first["revision"], second["revision"])
        self.assertNotEqual(first["checked_at"], second["checked_at"])
        self.assertTrue(first["content_version"])
        self.assertEqual(first["content_version"], second["content_version"])
        self.assertIn(f'data-revision="{second["revision"]}"', html)
        self.assertIn(f'data-content-version="{second["content_version"]}"', html)
        self.assertIn(
            f'<time id="availability-checked-at" datetime="{second["checked_at"]}">'
            f'{second["checked_at_display"]}</time>',
            html,
        )

    def test_live_and_empty_availability_include_the_local_refresh_script(self) -> None:
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        empty = self.client.get("/availability").get_data(as_text=True)
        self.assertIn('id="refresh-openings"', empty)
        self.assertIn("availability.js", empty)

        run_fixture_cycle(self.repo)
        fixture = self.client.get("/availability").get_data(as_text=True)
        self.assertIn('class="badge badge-fixture"', fixture)
        self.assertNotIn('id="refresh-openings"', fixture)
        self.assertNotIn("availability.js", fixture)

        self._seed_live_snapshot_and_claim()
        live = self.client.get("/availability").get_data(as_text=True)
        self.assertIn('id="refresh-openings" type="checkbox" checked', live)
        self.assertIn('data-revision-url="/availability/revision"', live)
        self.assertIn('id="refresh-status" role="status"', live)
        for section in ("snapshot-status", "open-slots", "active-rooms"):
            self.assertIn(f'id="{section}"', live)
        script = re.search(r'<script defer src="(/(?:[\w-]+/)*availability\.js)"></script>', live)
        self.assertIsNotNone(script)
        with self.app.test_client().get(script.group(1)) as resource:
            self.assertEqual(resource.status_code, 200)
            self.assertIn("javascript", resource.mimetype)

    def test_stale_live_snapshot_is_marked_without_changing_revision(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        before = self.client.get("/availability/revision").json
        self.assertNotIn("stale", before)
        with patch("study_room_sniper.web.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(CAMPUS_ZONE) + timedelta(minutes=3)
            after = self.client.get("/availability/revision").json
            page = self.client.get("/availability").get_data(as_text=True)
        self.assertTrue(after["stale"])
        self.assertEqual(before["revision"], after["revision"])
        self.assertIn("No live check has completed in the last two minutes.", page)

    def test_overnight_slot_displays_end_date_without_an_invalid_watch_link(self) -> None:
        observed = datetime.now(timezone.utc)
        next_day = self.tomorrow + timedelta(days=1)
        room = Room(25197, "Bluebonnet", 6, 3972, 6673, "https://libcal.utdallas.edu/space/25197")
        overnight = Slot(
            room.room_id, room.name, room.capacity,
            datetime.combine(self.tomorrow, time(23, 30), CAMPUS_ZONE),
            datetime.combine(next_day, time(0, 30), CAMPUS_ZONE),
            True, observed, room.booking_url,
        )
        run_live_cycle(self.repo, LiveAvailabilityReader((
            (_ScriptedScraper(AvailabilitySnapshot(observed, (room,), (overnight,))), 1),
        )))
        self._sign_in_student(self.client, "overnight", "overnight@example.test")
        html = self.client.get("/availability").get_data(as_text=True)
        self.assertIn("Upcoming free slots (1)", html)
        self.assertIn(f"ends {next_day.isoformat()}", html)
        self.assertIn("Book on LibCal", html)
        self.assertNotIn("Watch this window", html)

    def test_fixture_watch_match_is_labeled_as_a_demo(self) -> None:
        student = self.repo.get_or_create_student("sample", "sample@example.test")
        self.repo.create_watch(student["id"], self.tomorrow.isoformat(), "14:00", "15:00", 4)
        with redirect_stdout(StringIO()):
            run_fixture_cycle(self.repo)
        self._sign_in_student(self.client, "sample", "sample@example.test")
        html = self.client.get("/watches").get_data(as_text=True)
        self.assertIn("Fixture Study Room 01", html)
        self.assertIn("Sample match", html)
        self.assertNotIn("Live confirmation", html)

    def test_check_matching_slots_uses_edited_fields_without_saving(self) -> None:
        watch, _ = self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        page = self.client.get(
            f"/watches/new?target_date={self.tomorrow.isoformat()}&start_time=14:00&end_time=15:00"
        ).get_data(as_text=True)
        self.assertIn("Bluebonnet (MC 3.618)", page)
        data = {
            "csrf_token": _extract_csrf(page),
            "target_date": self.tomorrow.isoformat(),
            "start_time": "16:00",
            "end_time": "17:00",
            "min_group_size": "8",
            "action": "preview",
        }
        preview = self.client.post("/watches/new", data=data)
        self.assertEqual(preview.status_code, 200)
        html = preview.get_data(as_text=True)
        self.assertIn("Smart Austin Room (MC 3.232)", html)
        self.assertNotIn("Bluebonnet (MC 3.618)", html)
        self.assertIn('value="16:00"', html)
        self.assertEqual(len(self.repo.list_watches(watch["student_id"])), 1)

        saved = self.client.post("/watches/new", data={**data, "action": "save"})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(len(self.repo.list_watches(watch["student_id"])), 2)

    def test_watch_filter_capacity_and_invalid_inputs_get_actionable_feedback(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        availability = self.client.get(
            f"/availability?target_date={self.tomorrow.isoformat()}&min_group_size=11"
        ).get_data(as_text=True)
        self.assertIn("The largest listed room seats 10", availability)
        self.assertIn("It may not cover the selected date.", availability)
        self.assertNotIn("min_group_size=11", availability)
        form = self.client.get("/watches/new?min_group_size=11").get_data(as_text=True)
        self.assertIn("The largest listed room seats 10", form)
        self.assertNotIn('value="11"', form)
        invalid = self.client.post("/watches/new", data={
            "csrf_token": _extract_csrf(form),
            "target_date": self.tomorrow.isoformat(),
            "start_time": "16:00",
            "end_time": "14:00",
            "min_group_size": "4",
            "action": "preview",
        })
        self.assertEqual(invalid.status_code, 400)
        invalid_html = invalid.get_data(as_text=True)
        self.assertIn('aria-invalid="true" aria-describedby="end_time-error"', invalid_html)
        self.assertIn('id="end_time-error">End time must be later', invalid_html)
        malformed = self.client.post("/watches/new", data={"csrf_token": "\u2603"})
        self.assertEqual(malformed.status_code, 400)

    def test_operator_health_access_control_stats_and_no_pii(self) -> None:
        self._seed_live_snapshot_and_claim()

        # Record one failed live cycle so last_error_code and last_live_error_code are populated
        with transaction(self.db_path) as conn:
            cur = conn.execute(
                """INSERT INTO read_cycles (started_at, completed_at, status, rooms_expected, error_code)
                   VALUES (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                           'failed', 3, 'RateLimitError')"""
            )
            conn.execute("INSERT INTO live_read_cycles (read_cycle_id) VALUES (?)", (cur.lastrowid,))

        # Signed-out -> 403
        self.assertEqual(self.client.get("/operator/health").status_code, 403)

        # Student session -> 403
        student_client = self.app.test_client()
        self._sign_in_student(student_client, "alice123", "alice123@utdallas.edu")
        self.assertEqual(student_client.get("/operator/health").status_code, 403)

        # Operator session -> 200 with full stats and zero student PII
        op_client = self.app.test_client()
        op_login = self._sign_in_operator(op_client)
        self.assertEqual(op_login.status_code, 302)
        self.assertEqual(op_login.headers["Location"], "/operator/health")

        health_resp = op_client.get("/operator/health")
        self.assertEqual(health_resp.status_code, 200)
        html = health_resp.get_data(as_text=True)

        summary = self.repo.health_summary()
        self.assertEqual(summary["active_rooms_count"], 3)
        self.assertEqual(summary["free_slots_count"], 3)
        self.assertEqual(summary["last_error_code"], "RateLimitError")
        self.assertEqual(summary["last_live_error_code"], "RateLimitError")
        self.assertIsNotNone(summary["latest_snapshot_at"])

        self.assertIn(str(summary["latest_snapshot_at"]), html)
        self.assertIn("<dt>Active rooms</dt>", html)
        self.assertIn("<dd>3</dd>", html)
        self.assertIn("<dt>Upcoming free slots</dt>", html)
        self.assertIn("RateLimitError", html)
        self.assertNotIn("alice123", html)
        self.assertNotIn("bob456", html)
        self.assertNotIn("@utdallas.edu", html)

    def test_operator_health_flags_confirmation_failures_on_successful_reads(self) -> None:
        self._seed_live_snapshot_and_claim()
        with transaction(self.db_path) as conn:
            conn.execute("UPDATE live_read_cycles SET confirmation_failures = 1")
        self._sign_in_operator(self.client)
        html = self.client.get("/operator/health").get_data(as_text=True)
        self.assertIn("Recent failures", html)

    def test_no_libcal_booking_or_reservation_mutation_endpoints_exist(self) -> None:
        routes = {rule.rule: set(rule.methods or ()) for rule in self.app.url_map.iter_rules()}
        expected_app_routes = {
            "/",
            "/availability",
            "/availability/revision",
            "/demo/sign-in",
            "/demo/operator",
            "/demo/sign-out",
            "/watches",
            "/watches/new",
            "/watches/<int:watch_id>/cancel",
            "/operator/health",
            "/health",
            "/static/<path:filename>",
            "/web/static/<path:filename>",
        }
        self.assertTrue(set(routes).issubset(expected_app_routes), f"Unexpected routes: {set(routes) - expected_app_routes}")
        self.assertEqual(routes["/availability/revision"], {"GET", "HEAD", "OPTIONS"})
        for rule in routes:
            self.assertFalse(
                re.search(r"(reserve|pre-create|booking|libcal)", rule, re.IGNORECASE),
                f"Unexpected reservation/booking route: {rule}",
            )

    def test_srs_database_empty_string_falls_back_in_create_app_and_database_path(self) -> None:
        with TemporaryDirectory() as tmpdir:
            env_db = str(Path(tmpdir) / "env-fallback.sqlite3")
            with patch.dict(os.environ, {"SRS_DATABASE": "", "STUDY_ROOM_SNIPER_DB": env_db}, clear=False):
                self.assertEqual(database_path(), env_db)
                self.assertEqual(database_path(""), env_db)
                app = create_app({"TESTING": True})
                self.assertEqual(app.config["DATABASE"], env_db)
                self.assertEqual(app.extensions["db"].path, env_db)
                client = app.test_client()
                resp = self._sign_in_student(client, "empstu", "empstu@utdallas.edu")
                self.assertEqual(resp.status_code, 302)

            with patch.dict(os.environ, {"SRS_DATABASE": "", "STUDY_ROOM_SNIPER_DB": ""}, clear=False):
                self.assertEqual(database_path(), str(DEFAULT_DB_PATH))

    def test_cancel_watch_expires_due_returns_none_and_guards_large_watch_id(self) -> None:
        student = self.repo.get_or_create_student("canstu", "canstu@utdallas.edu")
        due_watch = self.repo.create_watch(student["id"], "2020-01-01", "08:00", "09:00", 2)
        self.assertIsNone(self.repo.cancel_watch(student["id"], due_watch["id"]))
        watches = self.repo.list_watches(student["id"])
        self.assertEqual(watches[0]["status"], "expired")

        active_watch = self.repo.create_watch(student["id"], self.tomorrow.isoformat(), "10:00", "11:00", 2)
        cancelled = self.repo.cancel_watch(student["id"], active_watch["id"])
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(self.repo.cancel_watch(student["id"], active_watch["id"]))

        self._sign_in_student(self.client, "canstu", "canstu@utdallas.edu")
        csrf = _extract_csrf(self.client.get("/watches").get_data(as_text=True))
        re_cancel = self.client.post(
            f"/watches/{active_watch['id']}/cancel",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertIn("not found in your list", re_cancel.get_data(as_text=True))
        self.assertEqual(self.client.get(f"/watches/{2**63}/cancel").status_code, 404)
        huge_post = self.client.post(
            f"/watches/{2**63}/cancel",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertIn("not found in your list", huge_post.get_data(as_text=True))

    def test_watch_form_time_parsing_past_end_capacity_prefill_and_active_count(self) -> None:
        self.assertEqual(_parse_hhmm_time("14:00"), time(14, 0))
        self.assertEqual(_parse_hhmm_time("14:00:00"), time(14, 0))
        self.assertIsNone(_parse_hhmm_time("14:00:30"))
        self.assertIsNone(_parse_hhmm_time("1400"))
        self.assertIsNone(_parse_hhmm_time("14:00:00.000001"))

        self._seed_live_snapshot_and_claim()  # student alice123 has 1 active watch; max capacity is 10
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")

        form_resp = self.client.get("/watches/new")
        self.assertEqual(form_resp.status_code, 200)
        form_html = form_resp.get_data(as_text=True)
        self.assertIn(f'value="{self.today.isoformat()}"', form_html)
        self.assertIn("You have 1 of 5 active watches.", form_html)

        csrf = _extract_csrf(form_html)
        over_cap = self.client.post(
            "/watches/new",
            data={
                "csrf_token": csrf,
                "target_date": self.tomorrow.isoformat(),
                "start_time": "10:00",
                "end_time": "11:00",
                "min_group_size": "11",
            },
            follow_redirects=False,
        )
        self.assertEqual(over_cap.status_code, 400)
        self.assertIn("up to 10", over_cap.get_data(as_text=True))

        fixed_now = datetime.combine(self.today, time(12, 0), CAMPUS_ZONE)
        with patch("study_room_sniper.web.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.combine.side_effect = datetime.combine
            past_end = self.client.post(
                "/watches/new",
                data={
                    "csrf_token": csrf,
                    "target_date": self.today.isoformat(),
                    "start_time": "10:00",
                    "end_time": "11:00",
                    "min_group_size": "4",
                },
                follow_redirects=False,
            )
        self.assertEqual(past_end.status_code, 400)
        self.assertIn("End time must be in the future for today.", past_end.get_data(as_text=True))

    def test_tz_label_rendered_separately_from_building_zone(self) -> None:
        self._seed_live_snapshot_and_claim()
        self._sign_in_student(self.client, "alice123", "alice123@utdallas.edu")
        expected_tz = datetime.combine(self.tomorrow, time(14, 0), CAMPUS_ZONE).tzname()

        for path in ("/watches", "/availability", f"/watches/new?target_date={self.tomorrow.isoformat()}"):
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                self.assertIn(f"PM {expected_tz}", html)
                self.assertNotIn("PM MC 3.618", html)

    def test_demo_sign_in_preserves_next_on_400_and_operator_health_footer_link(self) -> None:
        page = self.client.get("/demo/sign-in?next=/availability")
        csrf = _extract_csrf(page.get_data(as_text=True))
        bad_resp = self.client.post(
            "/demo/sign-in",
            data={"csrf_token": csrf, "netid": "!!!", "email": "bad", "next": "/availability"},
            follow_redirects=False,
        )
        self.assertEqual(bad_resp.status_code, 400)
        bad_html = bad_resp.get_data(as_text=True)
        self.assertIn('name="next" value="/availability"', bad_html)

        retry_csrf = _extract_csrf(bad_html)
        ok_resp = self.client.post(
            "/demo/sign-in",
            data={
                "csrf_token": retry_csrf,
                "netid": "nextstu",
                "email": "nextstu@utdallas.edu",
                "next": "/availability",
            },
            follow_redirects=False,
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertEqual(ok_resp.headers["Location"], "/availability")

        op_client = self.app.test_client()
        self._sign_in_operator(op_client)
        health_html = op_client.get("/operator/health").get_data(as_text=True)
        self.assertIn("Go to demo sign-in", health_html)
        self.assertNotIn("Return to watch list", health_html)

    def test_ui_deduplicates_capacity_suffix_formats_central_watch_windows_and_filters_categories(
        self,
    ) -> None:
        student = self.repo.get_or_create_student("uistu", "uistu@utdallas.edu")
        watch = self.repo.create_watch(
            student["id"], self.tomorrow.isoformat(), "14:00", "15:00", 4
        )
        observed = datetime.now(timezone.utc)
        rooms = (
            Room(
                25207,
                "Prickly Pear (MC 2.520) (Capacity 4)",
                4,
                3972,
                6673,
                "https://libcal.utdallas.edu/space/25207",
            ),
            Room(
                25198,
                "Smart Chili Room (MC 3.701) (Capacity 4)",
                4,
                4255,
                7112,
                "https://libcal.utdallas.edu/space/25198",
            ),
            Room(
                140582,
                "Mindfulness (MC 2.518) (Capacity 2)",
                2,
                16674,
                35207,
                "https://libcal.utdallas.edu/space/140582",
            ),
        )
        slots = (
            Slot(
                25207,
                "Prickly Pear (MC 2.520) (Capacity 4)",
                4,
                datetime.combine(self.tomorrow, time(14, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(14, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/25207",
            ),
            Slot(
                25198,
                "Smart Chili Room (MC 3.701) (Capacity 4)",
                4,
                datetime.combine(self.tomorrow, time(14, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(14, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/25198",
            ),
            Slot(
                140582,
                "Mindfulness (MC 2.518) (Capacity 2)",
                2,
                datetime.combine(self.tomorrow, time(11, 0), CAMPUS_ZONE),
                datetime.combine(self.tomorrow, time(11, 30), CAMPUS_ZONE),
                True,
                observed,
                "https://libcal.utdallas.edu/space/140582",
            ),
        )
        scraper = _ScriptedScraper(AvailabilitySnapshot(observed, rooms, slots))
        run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 3),)))

        self._sign_in_student(self.client, "uistu", "uistu@utdallas.edu")

        # 1. /availability strips trailing '(Capacity N)', uses non-zero-padded 12h times, and supports category filtering & quick-date chips
        avail_all = self.client.get("/availability").get_data(as_text=True)
        self.assertIn("Prickly Pear (MC 2.520)", avail_all)
        self.assertIn("Smart Chili Room (MC 3.701)", avail_all)
        self.assertNotIn("(Capacity 4)", avail_all)
        self.assertNotIn("(Capacity 2)", avail_all)
        self.assertIn("2:00 PM–2:30 PM", avail_all)
        self.assertNotIn("02:00 PM", avail_all)
        self.assertIn('aria-label="Book on LibCal: Prickly Pear (MC 2.520),', avail_all)
        self.assertIn('aria-label="Watch this window:', avail_all)
        self.assertIn('aria-label="View on LibCal: Prickly Pear (MC 2.520)"', avail_all)
        self.assertIn("Group Study", avail_all)
        self.assertIn("Smart Room", avail_all)
        self.assertIn("30 min", avail_all)
        self.assertIn("All dates", avail_all)
        self.assertIn("Today (", avail_all)
        self.assertIn("Tomorrow (", avail_all)

        avail_smart = self.client.get("/availability?category=smart").get_data(as_text=True)
        self.assertIn("Upcoming free slots (1)", avail_smart)
        self.assertIn("Listed active rooms (3)", avail_smart)

        avail_bad_cat = self.client.get("/availability?category=bogus")
        self.assertEqual(avail_bad_cat.status_code, 200)
        self.assertIn("Ignored invalid room category filter.", avail_bad_cat.get_data(as_text=True))

        # 2. /watches and /watches/<id>/cancel show 12-hour Central Time + 24-hour notation and clean room names
        watches_html = self.client.get("/watches").get_data(as_text=True)
        self.assertIn("2:00 PM–3:00 PM", watches_html)
        self.assertIn("(14:00–15:00)", watches_html)
        self.assertNotIn("(Capacity 4)", watches_html)

        cancel_html = self.client.get(f"/watches/{watch['id']}/cancel").get_data(as_text=True)
        self.assertIn("2:00 PM–3:00 PM", cancel_html)
        self.assertIn("(14:00 to 15:00)", cancel_html)

        # 3. Invalid POST to /watches/new renders top validation summary with anchor links
        form_page = self.client.get("/watches/new").get_data(as_text=True)
        bad_post = self.client.post(
            "/watches/new",
            data={
                "csrf_token": _extract_csrf(form_page),
                "target_date": self.tomorrow.isoformat(),
                "start_time": "15:00",
                "end_time": "14:00",
                "min_group_size": "2",
            },
        )
        self.assertEqual(bad_post.status_code, 400)
        bad_post_html = bad_post.get_data(as_text=True)
        self.assertIn('class="message message-error validation-summary"', bad_post_html)
        self.assertIn('href="#end_time"', bad_post_html)


if __name__ == "__main__":
    unittest.main()
