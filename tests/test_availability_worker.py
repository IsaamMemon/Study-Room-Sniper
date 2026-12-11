"""Checks for opening-hours enforcement and worker ownership."""

from datetime import date, datetime, time, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.response import addinfourl

from study_room_libcal import AvailabilityScraper, HttpResponse, LiveSourceConfig, Room, ValidationError
from study_room_sniper import create_app
from study_room_sniper.campus_time import CAMPUS_ZONE
from study_room_sniper.db import Repository, transaction
from study_room_sniper.worker import is_open, parse_open_windows, run_worker, worker_lock


class WorkerTests(unittest.TestCase):
    def test_worker_polls_only_during_open_windows_and_keeps_start_cadence(self):
        windows = parse_open_windows([
            {"opens": "2026-12-08T10:00:00-06:00", "closes": "2026-12-08T10:03:00-06:00"},
            {"opens": "2026-12-08T10:06:00-06:00", "closes": "2026-12-08T10:07:00-06:00"},
        ])
        now = windows[0].start - timedelta(seconds=30)
        elapsed = 0.0
        starts = []

        def advance(seconds):
            nonlocal now, elapsed
            now += timedelta(seconds=seconds)
            elapsed += seconds

        def cycle():
            self.assertTrue(is_open(windows, now))
            starts.append(now)
            advance(12)

        run_worker(cycle, windows, 75, once=False, clock=lambda: now,
                   monotonic=lambda: elapsed, sleep=advance)
        self.assertEqual(
            starts,
            [windows[0].start + timedelta(seconds=seconds) for seconds in (0, 75, 150)]
            + [windows[1].start],
        )

    def test_single_cycle_refuses_closed_interval(self):
        windows = parse_open_windows([
            {"opens": "2026-12-08T10:00:00-06:00", "closes": "2026-12-08T11:00:00-06:00"}
        ])
        closed = datetime(2026, 12, 8, 17, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "outside"):
            run_worker(lambda: self.fail("read was sent"), windows, 90, once=True, clock=lambda: closed)

    def test_worker_rejects_ambiguous_opening_intervals(self):
        with self.assertRaisesRegex(ValueError, "must include an offset"):
            parse_open_windows([{"opens": "2026-12-08T10:00", "closes": "2026-12-08T11:00"}])
        with self.assertRaisesRegex(ValueError, "overlap"):
            parse_open_windows([
                {"opens": "2026-12-08T10:00-06:00", "closes": "2026-12-08T11:00-06:00"},
                {"opens": "2026-12-08T10:30-06:00", "closes": "2026-12-08T12:00-06:00"},
            ])

    def test_worker_excludes_competing_worker_without_locking_app_database(self):
        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "app.sqlite")
            now = datetime(2026, 12, 8, 16, tzinfo=timezone.utc)
            with worker_lock(database) as checkpoint:
                with self.assertRaisesRegex(RuntimeError, "already using"):
                    with worker_lock(database):
                        self.fail("A second worker got the lock")
                with sqlite3.connect(database) as connection:
                    connection.execute("CREATE TABLE watches (id INTEGER)")
                connection.close()
                checkpoint.defer_restart(now, 90)
                checkpoint.defer_restart(now + timedelta(seconds=10), 60)
            with worker_lock(database) as checkpoint:
                self.assertEqual(checkpoint.remaining(now + timedelta(seconds=20)), 70)
                self.assertEqual(checkpoint.remaining(now + timedelta(seconds=90)), 0)

    def test_recovery_marks_only_abandoned_live_cycles(self):
        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "app.sqlite")
            repo = Repository(database)
            with transaction(database) as conn:
                for cycle_id in (1, 2):
                    conn.execute(
                        "INSERT INTO read_cycles (id, started_at, status, rooms_expected) "
                        "VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-2 hours'), 'running', 1)",
                        (cycle_id,),
                    )
                conn.execute("INSERT INTO live_read_cycles (read_cycle_id) VALUES (2)")
            with worker_lock(database):
                repo.mark_interrupted_live_cycles()
            with transaction(database) as conn:
                states = [tuple(row) for row in conn.execute(
                    "SELECT status, error_code FROM read_cycles ORDER BY id"
                )]
            self.assertEqual(states, [("running", None), ("failed", "WorkerInterrupted")])
            health = repo.health_summary()
            self.assertEqual(health["total_cycles_last_hour"], 1)
            self.assertEqual(health["failed_last_hour"], 1)
            self.assertEqual(health["live_failures_last_hour"], 1)

            with transaction(database) as conn:
                conn.execute(
                    """UPDATE read_cycles
                       SET completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-61 minutes')
                       WHERE id = 2"""
                )
            aged_health = repo.health_summary()
            self.assertEqual(aged_health["total_cycles_last_hour"], 0)
            self.assertEqual(aged_health["failed_last_hour"], 0)
            self.assertEqual(aged_health["live_failures_last_hour"], 0)

    def test_run_worker_sleeps_returned_deferral_before_resuming_interval(self):
        windows = parse_open_windows([
            {"opens": "2026-12-08T10:00:00Z", "closes": "2026-12-08T10:05:00Z"},
        ])
        now = windows[0].start
        sleeps = []
        cycles = 0

        def advance(seconds):
            nonlocal now
            sleeps.append(seconds)
            now += timedelta(seconds=seconds)

        def cycle():
            nonlocal cycles
            cycles += 1
            return 35.0 if cycles == 1 else None

        run_worker(
            cycle,
            windows,
            90,
            once=False,
            clock=lambda: now,
            monotonic=lambda: (now - windows[0].start).total_seconds(),
            sleep=advance,
        )
        self.assertEqual(sleeps[0], 35.0)
        self.assertEqual(sleeps[1], 90.0)


class WorkerCommandTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        app = create_app({"TESTING": True, "DATABASE": str(self.root / "test.sqlite")})
        self.runner = app.test_cli_runner()
        self.repository = app.extensions["db"]
        self.config = {
            "approval_reference": "local contract fixture",
            "requests_per_minute": 12,
            "interval_seconds": 90,
            "open_windows": [{
                "opens": "2026-12-08T10:00:00-06:00",
                "closes": "2026-12-08T11:00:00-06:00",
            }],
            "sources": [{
                "page_url": "https://libcal.utdallas.edu/spaces",
                "slots_url": "https://libcal.utdallas.edu/spaces/availability/grid",
                "slots_format": "libcal-grid",
                "room_ids": [24501, 24502],
            }],
        }

    def invoke_worker(self, *args):
        filepath = self.root / "availability.json"
        filepath.write_text(json.dumps(self.config), encoding="utf-8")
        return self.runner.invoke(args=["availability-worker", "--config", str(filepath), *args])

    def check_config(self):
        with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network call")):
            return self.invoke_worker("--check")

    def test_tracked_example_config_passes_check_without_network(self):
        example_path = Path(__file__).resolve().parents[1] / "availability-config.example.json"
        self.assertTrue(example_path.is_file())
        parsed = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["requests_per_minute"], 20)
        self.assertEqual(parsed["interval_seconds"], 30)
        self.assertEqual(len(parsed["sources"]), 3)
        self.assertEqual([len(src["room_ids"]) for src in parsed["sources"]], [9, 6, 1])
        all_rooms = {rid for src in parsed["sources"] for rid in src["room_ids"]}
        self.assertEqual(len(all_rooms), 16)
        self.assertIn(25207, parsed["sources"][0]["room_ids"])
        self.assertTrue(all_rooms.isdisjoint({25205, 25199, 25211}))
        self.assertTrue(all(src.get("ignore_unlisted_grid_rooms") is False for src in parsed["sources"]))
        self.assertTrue(all(src.get("allow_known_room_toggles") is True for src in parsed["sources"]))
        self.assertEqual(parsed["sources"][0].get("ignored_room_ids"), [25205])
        self.assertEqual(parsed["sources"][1].get("ignored_room_ids"), [25199, 25211])

        src0 = parsed["sources"][0]
        cfg0 = LiveSourceConfig(
            enabled=True,
            library_approved=True,
            page_url=src0["page_url"],
            slots_url=src0["slots_url"],
            slots_format=src0["slots_format"],
            expected_room_ids=tuple(src0["room_ids"]),
            grid_naive_local=src0["grid_naive_local"],
            ignore_unlisted_grid_rooms=src0["ignore_unlisted_grid_rooms"],
            ignored_room_ids=tuple(src0["ignored_room_ids"]),
            allow_known_room_toggles=src0["allow_known_room_toggles"],
        )
        rooms0 = tuple(
            Room(rid, f"Room {rid}", 6, 3972, 6673, f"https://libcal.utdallas.edu/space/{rid}")
            for rid in src0["room_ids"]
        )
        scraper0 = AvailabilityScraper(
            cfg0,
            campus_tz=CAMPUS_ZONE,
            grid_transport=lambda *_: HttpResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({
                    "slots": [{
                        "itemId": 999999,
                        "start": "2026-12-09 10:00:00",
                        "end": "2026-12-09 10:30:00",
                    }]
                }).encode("utf-8"),
            ),
        )
        with self.assertRaises(ValidationError):
            scraper0.poll_live(rooms=rooms0, target_dates=(date(2026, 12, 9),))

        with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network call")):
            result = self.runner.invoke(
                args=["availability-worker", "--config", str(example_path), "--check"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Configuration valid for 16 rooms across 3 sources.", result.output)

    def test_example_approval_placeholder_blocks_actual_worker_runs(self):
        example_path = Path(__file__).resolve().parents[1] / "availability-config.example.json"
        self.config = json.loads(example_path.read_text(encoding="utf-8"))
        with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network call")) as opener:
            for mode in ((), ("--once",)):
                with self.subTest(mode=mode):
                    result = self.invoke_worker(*mode)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertIn("Set approval_reference", result.output)
            opener.assert_not_called()

    def test_check_validates_without_reading_source(self):
        result = self.check_config()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("valid for 2 rooms", result.output)

    def test_check_rejects_invalid_optional_grid_config_fields(self):
        bad_cases = [
            ({"grid_naive_local": "true"}, "grid_naive_local"),
            ({"grid_naive_local": 1}, "grid_naive_local"),
            ({"ignore_unlisted_grid_rooms": "true"}, "ignore_unlisted_grid_rooms"),
            ({"ignore_unlisted_grid_rooms": 1}, "ignore_unlisted_grid_rooms"),
            ({"allow_known_room_toggles": "true"}, "allow_known_room_toggles"),
            ({"allow_known_room_toggles": 1}, "allow_known_room_toggles"),
            ({"ignored_room_ids": [True]}, "ignored_room_ids"),
            ({"ignored_room_ids": [0]}, "ignored_room_ids"),
            ({"ignored_room_ids": [-1]}, "ignored_room_ids"),
            ({"ignored_room_ids": "25205"}, "ignored_room_ids"),
            ({"ignored_room_ids": [25205, 25205]}, "duplicates"),
            ({"ignored_room_ids": [24501, 25205]}, "disjoint"),
            ({"slots_format": "json-feed", "ignore_unlisted_grid_rooms": True}, "libcal-grid"),
            ({"slots_format": "json-feed", "ignored_room_ids": [25205]}, "libcal-grid"),
            ({"slots_format": "json-feed", "allow_known_room_toggles": True}, "libcal-grid"),
            ({"unexpected_option": True}, "Unsupported"),
        ]
        base_source = dict(self.config["sources"][0])
        for overrides, expected_text in bad_cases:
            with self.subTest(overrides=overrides):
                self.config["sources"][0] = base_source | overrides
                result = self.check_config()
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn(expected_text.lower(), result.output.lower())
        self.config["sources"][0] = base_source

    def test_check_rejects_non_grid_path_and_duplicate_room_scope(self):
        source = self.config["sources"][0]
        original = source["slots_url"]
        source["slots_url"] = "https://libcal.utdallas.edu/"
        result = self.check_config()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("grid", result.output.lower())
        source["slots_url"] = original
        self.config["sources"].append(source.copy())
        result = self.check_config()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("room ID must appear exactly once", result.output)

    def test_once_cli_confirms_and_keeps_retry_after_across_restarts(self):
        now = datetime.now(timezone.utc)
        self.config["open_windows"] = [{
            "opens": (now - timedelta(hours=1)).isoformat(),
            "closes": (now + timedelta(hours=1)).isoformat(),
        }]
        self.config["sources"][0]["room_ids"] = [24501]
        tomorrow = now.astimezone(CAMPUS_ZONE).date() + timedelta(days=1)
        start = datetime.combine(tomorrow, time(14), CAMPUS_ZONE)
        student = self.repository.get_or_create_student("cli-demo", "cli-demo@example.test")
        self.repository.create_watch(student["id"], tomorrow.isoformat(), "14:00", "14:30", 4)
        catalogue = (
            b"<script>var resources=[];resources.push({eid:24501,lid:3972,gid:6673,"
            b'capacity:6,title:"Example room",url:"/space/24501"});</script>'
        )
        grid = json.dumps({"slots": [{
            "itemId": 24501,
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=30)).isoformat(),
        }]}).encode()
        calls = []
        throttle = False

        def respond(request, *, timeout):
            method = request.get_method()
            calls.append(method)
            headers = Message()
            if method == "POST":
                self.assertTrue(request.full_url.endswith("/spaces/availability/grid"))
                if throttle:
                    headers["Retry-After"] = "100"
                    raise HTTPError(request.full_url, 429, "Too Many Requests", headers, BytesIO())
                headers["Content-Type"] = "application/json"
                body = grid
            else:
                self.assertEqual(method, "GET")
                self.assertTrue(request.full_url.endswith("/spaces"))
                headers["Content-Type"] = "text/html"
                body = catalogue
            headers["Content-Length"] = str(len(body))
            return addinfourl(BytesIO(body), headers, request.full_url, code=200)

        with patch("urllib.request.OpenerDirector.open", side_effect=respond):
            initial = self.invoke_worker("--once")
            self.assertEqual(initial.exit_code, 0, initial.output)
            self.assertEqual(json.loads(initial.output)["watch_slot_items_claimed"], 1)
            self.assertEqual(calls, ["GET", "POST", "POST"])
            last_complete = self.repository.health_summary()["last_live_success_at"]

            restarted = self.invoke_worker("--once")
            self.assertEqual(restarted.exit_code, 1, restarted.output)
            self.assertIn("deferred", restarted.output)
            self.assertEqual(len(calls), 3)

            # Simulate expiry of the previous worker's rolling-minute window.
            path = self.root / "test.sqlite.worker-backoff"
            path.write_text((now - timedelta(seconds=1)).isoformat(), encoding="ascii")
            throttle = True
            failed = self.invoke_worker("--once")
            self.assertEqual(failed.exit_code, 1, failed.output)
            self.assertIn("RateLimitError", failed.output)
            self.assertEqual(calls, ["GET", "POST", "POST", "GET", "POST"])

            restarted = self.invoke_worker("--once")
            self.assertEqual(restarted.exit_code, 1, restarted.output)
            self.assertIn("deferred", restarted.output)
            self.assertEqual(len(calls), 5)
            deadline = datetime.fromisoformat(path.read_text(encoding="ascii"))
            self.assertGreater(deadline - datetime.now(timezone.utc), timedelta(seconds=60))
            health = self.repository.health_summary()
            self.assertEqual(health["last_live_success_at"], last_complete)
            self.assertEqual(health["live_failures_last_hour"], 1)

    def test_preflight_deferral_leaves_no_failed_cycle(self):
        from study_room_sniper.availability.reader import LiveAvailabilityReader, LivePollDeferred

        now = datetime.now(timezone.utc)
        self.config["open_windows"] = [{
            "opens": (now - timedelta(seconds=1)).isoformat(),
            "closes": (now + timedelta(minutes=2)).isoformat(),
        }]
        with patch.object(LiveAvailabilityReader, "preflight", side_effect=LivePollDeferred(
            "Wait for a complete read", retry_after_seconds=12,
        )), patch("urllib.request.OpenerDirector.open") as request:
            result = self.invoke_worker("--once")
        self.assertEqual(result.exit_code, 1)
        self.assertIn("deferred for 12 seconds", result.output)
        request.assert_not_called()
        with transaction(self.repository.path, immediate=False) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM read_cycles").fetchone()[0], 0)

    def test_locked_database_fails_the_cycle_cleanly(self):
        import sqlite3

        now = datetime.now(timezone.utc)
        self.config["open_windows"] = [{
            "opens": (now - timedelta(seconds=1)).isoformat(),
            "closes": (now + timedelta(minutes=2)).isoformat(),
        }]
        with patch(
            "study_room_sniper.cycles.run_live_cycle",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), patch("urllib.request.OpenerDirector.open") as request:
            result = self.invoke_worker("--once")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIsInstance(result.exception, sqlite3.Error)
        self.assertIn("OperationalError", result.output)
        request.assert_not_called()

    def test_three_request_budget_waits_for_fresh_catalogue_confirmation(self):
        now = datetime.now(timezone.utc)
        start = datetime.combine(now.astimezone(CAMPUS_ZONE).date() + timedelta(days=1), time(10), CAMPUS_ZONE)
        self.config.update(requests_per_minute=3, open_windows=[{
            "opens": now.isoformat(), "closes": (now + timedelta(minutes=5)).isoformat(),
        }])
        self.config["sources"][0].update(room_ids=[24501], allow_known_room_toggles=True)
        student = self.repository.get_or_create_student("budget", "budget@example.test")
        self.repository.create_watch(student["id"], start.date().isoformat(), "10:00", "10:30", 4)
        grid = json.dumps({"slots": [{"itemId": 24501, "start": start.isoformat(),
                                     "end": (start + timedelta(minutes=30)).isoformat()}]}).encode()
        catalogue = b'<script>resources.push({eid:24501,lid:11,gid:21,capacity:4,title:"Room A",url:"/space/24501"});</script>'
        elapsed = 0.0
        sent = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def respond(request, *, timeout):
            sent.append(elapsed)
            is_grid = request.get_method() == "POST"
            headers = Message()
            headers["Content-Type"] = "application/json" if is_grid else "text/html"
            return addinfourl(BytesIO(grid if is_grid else catalogue), headers, request.full_url, code=200)

        with patch("urllib.request.OpenerDirector.open", side_effect=respond), \
             patch("study_room_libcal.RollingRateLimiter._now_locked", side_effect=lambda: elapsed), \
             patch("study_room_sniper.availability_command.sleep", side_effect=advance):
            result = self.invoke_worker("--once")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output)["watch_slot_items_claimed"], 1)
        self.assertEqual(sent, [0.0, 0.0, 60.0, 60.0])

    def test_once_pure_json_by_default_and_show_emails_writes_to_stderr_within_rate_limit(self):
        now = datetime.now(timezone.utc)
        self.config["requests_per_minute"] = 15
        self.config["open_windows"] = [{
            "opens": (now - timedelta(hours=1)).isoformat(),
            "closes": (now + timedelta(hours=1)).isoformat(),
        }]
        self.config["sources"][0]["room_ids"] = [25197]
        self.config["sources"][0]["grid_naive_local"] = True
        self.config["sources"][0]["ignore_unlisted_grid_rooms"] = True
        self.config["sources"][0]["ignored_room_ids"] = [25205, 25207]

        tomorrow = now.astimezone(CAMPUS_ZONE).date() + timedelta(days=1)
        start = datetime.combine(tomorrow, time(14), CAMPUS_ZONE)
        student = self.repository.get_or_create_student("cli-email", "cli-email@example.test")
        self.repository.create_watch(student["id"], tomorrow.isoformat(), "14:00", "14:30", 4)
        self.repository.create_watch(student["id"], tomorrow.isoformat(), "14:00", "14:30", 2)

        catalogue = (
            b"<script>var resources=[];resources.push({eid:25197,lid:3972,gid:6673,"
            b'capacity:6,title:"Bluebonnet (MC 3.618)",url:"/space/25197"});</script>'
        )
        grid = json.dumps({
            "slots": [
                {
                    "itemId": 25197,
                    "start": start.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                    "end": (start + timedelta(minutes=30)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                },
                {
                    "itemId": 25205,
                    "start": start.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                    "end": (start + timedelta(minutes=30)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                },
            ]
        }).encode()
        calls = []

        def respond(request, *, timeout):
            method = request.get_method()
            calls.append(method)
            headers = Message()
            if method == "POST":
                self.assertEqual(request.get_header("Referer"), "https://libcal.utdallas.edu/spaces")
                headers["Content-Type"] = "application/json"
                body = grid
            else:
                headers["Content-Type"] = "text/html"
                body = catalogue
            headers["Content-Length"] = str(len(body))
            return addinfourl(BytesIO(body), headers, request.full_url, code=200)

        backoff_path = self.root / "test.sqlite.worker-backoff"
        with patch("urllib.request.OpenerDirector.open", side_effect=respond):
            # Default: pure JSON on stdout, nothing on stderr
            default_res = self.invoke_worker("--once")
            self.assertEqual(default_res.exit_code, 0, default_res.output)
            self.assertEqual(default_res.stderr, "")
            default_payload = json.loads(default_res.output)
            self.assertEqual(default_payload["watch_slot_items_claimed"], 2)
            self.assertLessEqual(len(calls), self.config["requests_per_minute"])
            self.assertTrue(backoff_path.is_file())

            # Clear backoff and add a new matching watch, then test --show-emails
            backoff_path.write_text((now - timedelta(seconds=1)).isoformat(), encoding="ascii")
            calls.clear()
            student2 = self.repository.get_or_create_student("cli-email-2", "cli-email-2@example.test")
            self.repository.create_watch(student2["id"], tomorrow.isoformat(), "14:00", "14:30", 4)

            email_res = self.invoke_worker("--once", "--show-emails")
            self.assertEqual(email_res.exit_code, 0, email_res.output)
            stdout_payload = json.loads(email_res.stdout)
            self.assertEqual(stdout_payload["watch_slot_items_claimed"], 1)
            self.assertEqual(stdout_payload["alert_recipients"], 1)
            self.assertIn("--- SIMULATED EMAIL (not sent) ---", email_res.stderr)
            self.assertIn("To: cli-email-2@example.test", email_res.stderr)
            self.assertIn("Subject: Study room opening: 1 match", email_res.stderr)
            self.assertIn("The last library check confirmed", email_res.stderr)
            self.assertIn("Bluebonnet (MC 3.618)", email_res.stderr)
            self.assertIn("https://libcal.utdallas.edu/space/25197", email_res.stderr)
            self.assertLessEqual(len(calls), self.config["requests_per_minute"])
            self.assertTrue(backoff_path.is_file())


if __name__ == "__main__":
    unittest.main()
