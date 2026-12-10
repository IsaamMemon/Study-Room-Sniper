"""Deterministic unit tests for S-01 rate limiter, fail-closed client, and CLI.

Zero live network calls: all tests use injected clocks and fake transport stubs.
Python 3.11 standard library only (runs cleanly under both ``python`` and ``python -S``).
"""

from __future__ import annotations

import http.client
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import Mapping
from urllib.parse import parse_qs

import cli
from study_room_libcal import (
    AvailabilityScraper,
    ConfirmationResult,
    FetchError,
    HARD_MAX_REQUESTS_PER_MINUTE,
    HttpResponse,
    LiveSourceConfig,
    ParseError,
    RateLimitError,
    RedirectError,
    RollingRateLimiter,
    Room,
    SourcePolicyError,
    ValidationError,
    WINDOW_SECONDS,
    parse_retry_after,
    validate_live_url,
)
from study_room_libcal.client import (
    _FailClosedRedirectHandler,
    _build_urllib_transport,
    build_read_only_opener,
    validate_request_headers,
)
from study_room_libcal.limiter import MAX_RETRY_AFTER_SECONDS, MIN_RETRY_AFTER_SECONDS
from study_room_libcal.parser import parse_rooms_html, parse_slots_json

SPIKE_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = SPIKE_DIR / "fixtures"
CST = timezone(timedelta(hours=-6))
UTC = timezone.utc

LIVE_PAGE_URL = "https://libcal.utdallas.edu/spaces?lid=3972&gid=6673"
LIVE_SLOTS_URL = "https://libcal.utdallas.edu/spaces/availability/grid"


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES_DIR / name).read_bytes()


def _fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class FakeClock:
    """Deterministic paired monotonic + UTC clock for zero-sleep tests."""

    def __init__(
        self,
        *,
        monotonic_start: float = 1000.0,
        utc_start: datetime = datetime(2026, 11, 10, 16, 0, 0, tzinfo=UTC),
    ) -> None:
        self.mono = float(monotonic_start)
        self.utc = utc_start

    def monotonic(self) -> float:
        return self.mono

    def now_utc(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.utc = self.utc + timedelta(seconds=seconds)


class TestRetryAfterAndRollingRateLimiter(unittest.TestCase):
    """Shared rolling-60s max-20/min limiter, ADR-02 reservation, and Retry-After parsing."""

    def test_constants_match_qr05(self) -> None:
        self.assertEqual(HARD_MAX_REQUESTS_PER_MINUTE, 20)
        self.assertEqual(WINDOW_SECONDS, 60.0)

    def test_parse_retry_after_delta_http_date_and_fallbacks(self) -> None:
        now = datetime(2026, 11, 10, 16, 0, 0, tzinfo=UTC)

        # Positive numeric delta-seconds
        self.assertEqual(parse_retry_after("45", now_utc=now, default_seconds=60.0), 45.0)
        self.assertEqual(parse_retry_after(" 2.5 ", now_utc=now, default_seconds=60.0), 2.5)

        # Zero delta clamps to conservative positive floor (never zero-delay spin-retry)
        zero_delay = parse_retry_after("0", now_utc=now, default_seconds=60.0)
        self.assertGreater(zero_delay, 0.0)

        # RFC 9110 HTTP-date (future)
        self.assertEqual(
            parse_retry_after("Tue, 10 Nov 2026 16:02:30 GMT", now_utc=now, default_seconds=60.0),
            150.0,
        )

        # Past HTTP-date clamps to conservative positive floor
        past_delay = parse_retry_after(
            "Tue, 10 Nov 2026 15:59:00 GMT",
            now_utc=now,
            default_seconds=60.0,
        )
        self.assertGreater(past_delay, 0.0)

        # Missing, empty, negative, NaN, inf, malformed -> conservative default_seconds
        for raw in (None, "", "   ", "-5", "NaN", "Infinity", "-Infinity", "not-a-header"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    parse_retry_after(raw, now_utc=now, default_seconds=75.0),
                    75.0,
                )

    def test_rejects_invalid_cap_and_reservation_bounds(self) -> None:
        clock = FakeClock()
        for bad_cap in (0, -1, 21, 100, True, False, "20"):
            with self.subTest(bad_cap=bad_cap):
                with self.assertRaises(ValidationError):
                    RollingRateLimiter(bad_cap, clock=clock.monotonic)  # type: ignore[arg-type]

        for bad_reserved in (-1, 5, 6, True):
            with self.subTest(bad_reserved=bad_reserved):
                with self.assertRaises(ValidationError):
                    RollingRateLimiter(
                        5,
                        clock=clock.monotonic,
                        reserved_for_scheduled=bad_reserved,  # type: ignore[arg-type]
                    )

    def test_enforces_hard_20_per_rolling_minute_across_all_request_kinds(self) -> None:
        clock = FakeClock(monotonic_start=0.0)
        limiter = RollingRateLimiter(20, clock=clock.monotonic)

        kinds = (["poll"] * 12) + (["confirm"] * 5) + (["retry"] * 3)
        self.assertEqual(len(kinds), 20)
        for kind in kinds:
            limiter.acquire_or_raise(kind=kind)

        self.assertEqual(limiter.current_count(), 20)
        self.assertEqual(limiter.remaining(), 0)

        # 21st request of ANY kind fails closed with positive retry_after
        for kind in ("poll", "confirm", "retry"):
            with self.subTest(kind=kind):
                with self.assertRaises(RateLimitError) as ctx:
                    limiter.acquire_or_raise(kind=kind)
                self.assertIsNotNone(ctx.exception.retry_after_seconds)
                self.assertGreater(ctx.exception.retry_after_seconds, 0.0)

        # Still blocked at 59.999s; expires at exact 60.0s rolling window boundary
        clock.advance(59.999)
        self.assertEqual(limiter.current_count(), 20)
        with self.assertRaises(RateLimitError):
            limiter.acquire_or_raise("poll")

        clock.advance(0.001)
        self.assertEqual(limiter.current_count(), 0)
        self.assertEqual(limiter.remaining(), 20)
        limiter.acquire_or_raise("poll")
        self.assertEqual(limiter.current_count(), 1)

    def test_configurable_lower_cap_and_staggered_rolling_expiry(self) -> None:
        clock = FakeClock(monotonic_start=100.0)
        limiter = RollingRateLimiter(5, clock=clock.monotonic)

        for i in range(5):
            limiter.acquire_or_raise("poll")
            if i < 4:
                clock.advance(10.0)

        # Timestamps at 100, 110, 120, 130, 140; currently mono=140
        with self.assertRaises(RateLimitError) as ctx:
            limiter.acquire_or_raise("poll")
        self.assertAlmostEqual(ctx.exception.retry_after_seconds or 0.0, 20.0, places=6)

        # Advance to mono=160 -> timestamp at 100 expires; 1 slot frees up
        clock.advance(20.0)
        self.assertEqual(limiter.current_count(), 4)
        self.assertEqual(limiter.remaining(), 1)
        limiter.acquire_or_raise("confirm")
        self.assertEqual(limiter.current_count(), 5)

        # Next attempt blocked until timestamp at 110 expires (10s later)
        with self.assertRaises(RateLimitError) as ctx2:
            limiter.acquire_or_raise("poll")
        self.assertAlmostEqual(ctx2.exception.retry_after_seconds or 0.0, 10.0, places=6)

    def test_reserved_for_scheduled_defers_confirmations_and_retries_under_load(self) -> None:
        clock = FakeClock(monotonic_start=0.0)
        limiter = RollingRateLimiter(
            max_requests_per_minute=10,
            clock=clock.monotonic,
            reserved_for_scheduled=3,
        )

        # Per-kind ADR-02 reservation: non-poll requests (confirm + retry) are capped
        # at (cap - reserved) = 7, leaving 3 slots guaranteed for scheduled polls.
        for _ in range(5):
            limiter.acquire_or_raise("confirm")
        for _ in range(2):
            limiter.acquire_or_raise("retry")

        self.assertEqual(limiter.current_count(), 7)
        self.assertEqual(limiter.remaining("confirm"), 0)
        self.assertEqual(limiter.remaining("retry"), 0)
        self.assertEqual(limiter.remaining("poll"), 3)

        # 8th non-poll request defers to protect the 3 reserved scheduled poll slots
        with self.assertRaises(RateLimitError) as ctx_confirm:
            limiter.acquire_or_raise("confirm")
        self.assertGreater(ctx_confirm.exception.retry_after_seconds or 0.0, 0.0)
        with self.assertRaises(RateLimitError):
            limiter.acquire_or_raise("retry")

        # Scheduled polls can still consume all 3 reserved slots
        for _ in range(3):
            limiter.acquire_or_raise("poll")
        self.assertEqual(limiter.current_count(), 10)
        self.assertEqual(limiter.remaining("poll"), 0)

        with self.assertRaises(RateLimitError):
            limiter.acquire_or_raise("poll")

    def test_replay_cadence_steady_state_polls_do_not_starve_confirmations(self) -> None:
        """ADR-02 steady-state: 10 polls/min + reserved=10 still allows 10 confirms under cap 20."""
        clock = FakeClock(monotonic_start=0.0)
        limiter = RollingRateLimiter(
            max_requests_per_minute=20,
            clock=clock.monotonic,
            reserved_for_scheduled=10,
        )

        # 10 scheduled polls run at 6s intervals (matching replay.py cadence)
        for i in range(10):
            limiter.acquire_or_raise("poll")
            if i < 9:
                clock.advance(6.0)

        self.assertEqual(limiter.current_count(), 10)
        self.assertEqual(limiter.remaining("poll"), 10)
        self.assertEqual(limiter.remaining("confirm"), 10)

        # Confirmations succeed up to the remaining 10 slots (total 20/20)
        for _ in range(10):
            limiter.acquire_or_raise("confirm")
        self.assertEqual(limiter.current_count(), 20)

        # 11th confirmation defers cleanly
        with self.assertRaises(RateLimitError) as ctx:
            limiter.acquire_or_raise("confirm")
        self.assertGreater(ctx.exception.retry_after_seconds or 0.0, 0.0)

    def test_limiter_float_boundary_backwards_clock_and_multithreaded_cap(self) -> None:
        # Float boundary t=0.4, now=60.4 must expire cleanly and never return retry_after_seconds=0.0
        clock = FakeClock(monotonic_start=0.4)
        limiter = RollingRateLimiter(1, clock=clock.monotonic)
        limiter.acquire_or_raise("poll")

        clock.mono = 60.399999999999
        with self.assertRaises(RateLimitError) as ctx:
            limiter.acquire_or_raise("poll")
        self.assertGreater(ctx.exception.retry_after_seconds or 0.0, 0.0)

        clock.mono = 60.4
        self.assertEqual(limiter.current_count(), 0)
        limiter.acquire_or_raise("poll")

        # Backwards monotonic clock jump is clamped so entries/cooldowns do not break
        clock.mono = 10.0
        self.assertEqual(limiter.current_count(), 1)
        with self.assertRaises(RateLimitError):
            limiter.acquire_or_raise("poll")

        # Multi-threaded stress test: zero IndexError/exceptions and zero QR-05 cap breaches
        mt_clock_lock = threading.Lock()
        mt_now = [0.0]

        def read_mt_clock() -> float:
            with mt_clock_lock:
                return mt_now[0]

        mt_limiter = RollingRateLimiter(
            max_requests_per_minute=20,
            clock=read_mt_clock,
            reserved_for_scheduled=5,
        )
        admitted: list[tuple[float, str]] = []
        admitted_lock = threading.Lock()
        unexpected_errors: list[BaseException] = []

        def worker(idx: int) -> None:
            kind = ("poll", "confirm", "retry")[idx % 3]
            for _ in range(80):
                try:
                    ts = mt_limiter.acquire_or_raise(kind=kind)
                    with admitted_lock:
                        admitted.append((ts, kind))
                except RateLimitError:
                    pass
                except BaseException as exc:  # pragma: no cover
                    unexpected_errors.append(exc)

        for step in range(4):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            with mt_clock_lock:
                mt_now[0] += 30.0

        self.assertEqual(unexpected_errors, [])
        self.assertGreater(len(admitted), 0)
        # Verify strict QR-05 invariant: <= 20 admitted in any rolling 60s window
        timestamps = sorted(ts for ts, _ in admitted)
        for i, t_end in enumerate(timestamps):
            in_window = [t for t in timestamps[: i + 1] if t > t_end - 60.0]
            self.assertLessEqual(len(in_window), 20)

    def test_retry_after_extremes_subsecond_bogus_tz_and_active_longer_cooldown(self) -> None:
        now = datetime(2026, 11, 10, 16, 0, 0, tzinfo=UTC)

        # Extreme HTTP-date (year 9999 -1200 overflows UTC conversion) -> safe fallback
        self.assertEqual(
            parse_retry_after("Fri, 31 Dec 9999 23:59:59 -1200", now_utc=now, default_seconds=60.0),
            60.0,
        )
        # Huge delta-seconds capped to MAX_RETRY_AFTER_SECONDS (no inf crashing health())
        self.assertEqual(
            parse_retry_after("9" * 308, now_utc=now, default_seconds=60.0),
            MAX_RETRY_AFTER_SECONDS,
        )
        self.assertEqual(
            parse_retry_after("9" * 400, now_utc=now, default_seconds=60.0),
            MAX_RETRY_AFTER_SECONDS,
        )
        # Sub-second delta clamped up to MIN_RETRY_AFTER_SECONDS floor
        self.assertEqual(
            parse_retry_after("0.000001", now_utc=now, default_seconds=60.0),
            MIN_RETRY_AFTER_SECONDS,
        )
        # Bogus timezone HTTP-date falls back to default_seconds
        self.assertEqual(
            parse_retry_after("Tue, 10 Nov 2026 16:02:00 FOO", now_utc=now, default_seconds=45.0),
            45.0,
        )

        # Active longer cooldown: shorter Retry-After returns effective remaining cooldown
        clock = FakeClock(monotonic_start=100.0)
        limiter = RollingRateLimiter(20, clock=clock.monotonic)
        first = limiter.record_retry_after("120", now_utc=now, default_seconds=60.0)
        self.assertEqual(first, 120.0)
        clock.advance(20.0)
        second = limiter.record_retry_after("10", now_utc=now, default_seconds=60.0)
        self.assertEqual(second, 100.0)
        self.assertEqual(limiter.cooldown_remaining(), 100.0)


class TestUrlPolicyAndStdlibRedirectHandler(unittest.TestCase):
    """Zero-credential URL/header policy and real stdlib OpenerDirector redirect safety."""

    def test_validate_live_url_enforces_https_allowlist_and_zero_credentials(self) -> None:
        allowed = ("libcal.utdallas.edu",)
        self.assertEqual(validate_live_url(LIVE_PAGE_URL, allowed), LIVE_PAGE_URL)

        bad_urls = [
            "http://libcal.utdallas.edu/spaces",
            "https://evil.example.com/spaces",
            "https://user:pass@libcal.utdallas.edu/spaces",
            "https://netid@libcal.utdallas.edu/spaces",
            "https://[libcal.utdallas.edu/spaces",
            "https://libcal.utdallas.edu:8443/spaces",
            "https://libcal.utdallas.edu/spaces?token=secret",
            "https://libcal.utdallas.edu/spaces?password=pw",
            "javascript:alert(1)",
            "file:///etc/passwd",
            " https://libcal.utdallas.edu/spaces ",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(SourcePolicyError):
                    validate_live_url(url, allowed)

    def test_validate_request_headers_rejects_credential_headers(self) -> None:
        self.assertEqual(
            validate_request_headers({"Accept": "application/json"}),
            {"Accept": "application/json"},
        )
        for bad_headers in (
            {"Authorization": "Bearer secret"},
            {"authorization": "Basic abc"},
            {"Cookie": "session=xyz"},
            {"COOKIE": "sid=1"},
            {"Proxy-Authorization": "Basic abc"},
            {"X-Test": "line1\r\nInjected: 1"},
        ):
            with self.subTest(bad_headers=bad_headers):
                with self.assertRaises(SourcePolicyError):
                    validate_request_headers(bad_headers)

    def test_real_stdlib_opener_has_no_cookies_or_auth_and_fails_closed_on_redirects(self) -> None:
        opener = build_read_only_opener()
        handler_types = tuple(type(h) for h in opener.handlers)

        self.assertIn(_FailClosedRedirectHandler, handler_types)
        self.assertIn(urllib.request.HTTPSHandler, handler_types)
        self.assertNotIn(urllib.request.HTTPCookieProcessor, handler_types)
        self.assertNotIn(urllib.request.HTTPBasicAuthHandler, handler_types)
        self.assertNotIn(urllib.request.HTTPDigestAuthHandler, handler_types)
        self.assertNotIn(urllib.request.HTTPHandler, handler_types)
        self.assertNotIn(urllib.request.FileHandler, handler_types)
        self.assertNotIn(urllib.request.FTPHandler, handler_types)

        # Directly exercise the redirect handler across 3xx codes and verify fp is closed
        redirect_handler = next(
            h for h in opener.handlers if isinstance(h, _FailClosedRedirectHandler)
        )
        req = urllib.request.Request(LIVE_PAGE_URL, method="GET")
        headers = Message()
        headers["Location"] = "https://libcal.utdallas.edu/login"

        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                fp = io.BytesIO(b"redirect")
                method = getattr(redirect_handler, f"http_error_{code}")
                with self.assertRaises(RedirectError):
                    method(req, fp, code, "Redirect", headers)
                self.assertTrue(fp.closed)

        fp_req = io.BytesIO(b"redirect")
        with self.assertRaises(RedirectError):
            redirect_handler.redirect_request(
                req,
                fp_req,
                302,
                "Found",
                headers,
                "https://libcal.utdallas.edu/login",
            )
        self.assertTrue(fp_req.closed)

    def test_real_opener_director_dispatch_raises_redirect_error_via_urllib_transport(self) -> None:
        """Exercise the full OpenerDirector -> HTTPErrorProcessor -> _FailClosedRedirectHandler path."""

        class _InMemory302HttpsHandler(urllib.request.BaseHandler):
            handler_order = 100

            def https_open(self, req: urllib.request.Request) -> object:
                headers = Message()
                headers["Location"] = "https://sso.utdallas.edu/login"
                resp = urllib.request.addinfourl(
                    io.BytesIO(b""),
                    headers,
                    req.full_url,
                    code=302,
                )
                resp.msg = "Found"
                return resp

        opener = urllib.request.OpenerDirector()
        opener.add_handler(_InMemory302HttpsHandler())
        opener.add_handler(_FailClosedRedirectHandler())
        opener.add_handler(urllib.request.HTTPErrorProcessor())
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())

        transport = _build_urllib_transport(opener, max_response_bytes=1024)
        with self.assertRaises(RedirectError):
            transport(LIVE_PAGE_URL, 5.0, {"Accept": "text/html"})


class TestAvailabilityScraperSafetyAndState(unittest.TestCase):
    """Fail-closed offline & live stub behavior, 429 handling, health aging, confirmations."""

    def setUp(self) -> None:
        self.html_bytes = _fixture_bytes("public_rooms_page.html")
        self.html_text = _fixture_text("public_rooms_page.html")
        self.cycle1_bytes = _fixture_bytes("slots_cycle_1.json")
        self.cycle2_bytes = _fixture_bytes("slots_cycle_2.json")
        self.malformed_bytes = _fixture_bytes("malformed_slots.json")
        self.rooms = parse_rooms_html(self.html_text)

    def _make_live_config(self, **overrides: object) -> LiveSourceConfig:
        params: dict[str, object] = {
            "enabled": True,
            "library_approved": True,
            "page_url": LIVE_PAGE_URL,
            "slots_url": LIVE_SLOTS_URL,
            "max_requests_per_minute": 20,
            "timeout_seconds": 5.0,
            "max_response_bytes": 500_000,
            "default_retry_after_seconds": 60.0,
        }
        params.update(overrides)
        return LiveSourceConfig(**params)  # type: ignore[arg-type]

    def test_live_mode_off_by_default_and_requires_both_flags(self) -> None:
        called = False

        def _never_called(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            nonlocal called
            called = True
            raise AssertionError("Transport must not be invoked when live mode is disabled")

        start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        end = datetime(2026, 11, 10, 10, 30, tzinfo=CST)

        # Default config (None) -> live OFF
        default_scraper = AvailabilityScraper(transport=_never_called)
        with self.assertRaises(SourcePolicyError):
            default_scraper.poll_live()
        with self.assertRaises(SourcePolicyError):
            default_scraper.confirm_slot_live(24501, start, end, rooms=self.rooms)

        # Enabled without library_approved, and library_approved without enabled
        for enabled, approved in ((True, False), (False, True)):
            with self.subTest(enabled=enabled, approved=approved):
                cfg = self._make_live_config(enabled=enabled, library_approved=approved)
                scraper = AvailabilityScraper(cfg, transport=_never_called)
                with self.assertRaises(SourcePolicyError):
                    scraper.poll_live()
                with self.assertRaises(SourcePolicyError):
                    scraper.confirm_slot_live(24501, start, end, rooms=self.rooms)

        self.assertFalse(called)

    def test_offline_load_fixture_preserves_last_good_snapshot_on_bad_data(self) -> None:
        clock = FakeClock(monotonic_start=10.0)
        scraper = AvailabilityScraper(
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )

        t1 = datetime(2026, 11, 10, 9, 55, 0, tzinfo=CST)
        snap1, openings1 = scraper.load_fixture(self.html_text, self.cycle1_bytes, checked_at=t1)
        self.assertEqual(openings1, ())
        self.assertEqual(scraper.last_good_snapshot, snap1)

        clock.advance(60.0)
        t2 = datetime(2026, 11, 10, 9, 57, 0, tzinfo=CST)
        snap2, openings2 = scraper.load_fixture(self.html_text, self.cycle2_bytes, checked_at=t2)
        self.assertEqual(len(openings2), 1)
        self.assertEqual(openings2[0].room_id, 24501)
        self.assertEqual(scraper.last_good_snapshot, snap2)

        # Cycle 3: malformed payload fails closed without mutating last_good_snapshot or checked_at
        clock.advance(60.0)
        t3 = datetime(2026, 11, 10, 9, 59, 0, tzinfo=CST)
        with self.assertRaises(ValidationError):
            scraper.load_fixture(self.html_text, self.malformed_bytes, checked_at=t3)

        self.assertIs(scraper.last_good_snapshot, snap2)
        self.assertEqual(scraper.last_good_snapshot.checked_at, t2)
        health = scraper.health()
        self.assertEqual(health.last_successful_read_at, t2)
        self.assertEqual(health.failed_reads_last_hour, 1)
        self.assertEqual(health.total_successful_reads, 2)
        self.assertEqual(health.total_failed_reads, 1)
        self.assertEqual(health.last_error_type, "ValidationError")

    def test_live_poll_cycles_and_forbidden_headers_rejection(self) -> None:
        clock = FakeClock(monotonic_start=0.0)
        seen_requests: list[tuple[str, Mapping[str, str]]] = []
        slots_responses = [self.cycle1_bytes, self.cycle2_bytes]

        def fake_transport(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            seen_requests.append((url, dict(headers)))
            if url == LIVE_PAGE_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    body=self.html_bytes,
                )
            return HttpResponse(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=slots_responses.pop(0),
            )

        scraper = AvailabilityScraper(
            self._make_live_config(),
            transport=fake_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )

        # Rejects credential headers before touching transport or rate limiter
        with self.assertRaises(SourcePolicyError):
            scraper.poll_live(headers={"Authorization": "Bearer nope"})
        with self.assertRaises(SourcePolicyError):
            scraper.poll_live(headers={"Cookie": "sid=nope"})
        self.assertEqual(len(seen_requests), 0)
        self.assertEqual(scraper.limiter.current_count(), 0)

        # Cycle 1
        snap1, openings1 = scraper.poll_live()
        self.assertEqual(openings1, ())
        self.assertEqual(snap1.checked_at, clock.now_utc())
        self.assertEqual(scraper.limiter.current_count(), 2)

        # Cycle 2
        clock.advance(30.0)
        snap2, openings2 = scraper.poll_live()
        self.assertEqual(len(openings2), 1)
        self.assertEqual(openings2[0].room_id, 24501)
        self.assertEqual(snap2.checked_at, clock.now_utc())
        self.assertEqual(scraper.limiter.current_count(), 4)

        for _, req_headers in seen_requests:
            lowered = {k.lower() for k in req_headers}
            self.assertNotIn("authorization", lowered)
            self.assertNotIn("cookie", lowered)

    def test_default_limiter_leaves_room_for_scheduled_poll(self) -> None:
        clock = FakeClock()
        requests = []

        def transport(url, timeout, headers):
            requests.append(url)
            if url == LIVE_PAGE_URL:
                return HttpResponse(200, {"Content-Type": "text/html"}, self.html_bytes)
            return HttpResponse(200, {"Content-Type": "application/json"}, self.cycle2_bytes)

        scraper = AvailabilityScraper(
            self._make_live_config(), transport=transport,
            utc_clock=clock.now_utc, monotonic_clock=clock.monotonic,
        )
        start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        end = start + timedelta(minutes=30)
        for _ in range(18):
            result = scraper.confirm_slot_live(24501, start, end, rooms=self.rooms)
            self.assertTrue(result.confirmed_bookable)
        self.assertEqual(scraper.confirm_slot_live(24501, start, end, rooms=self.rooms).status, "deferred")
        scraper.poll_live()
        self.assertEqual(requests, [LIVE_SLOTS_URL] * 18 + [LIVE_PAGE_URL, LIVE_SLOTS_URL])

        # At a two-request cap, a confirmation can still read both catalogue and grid.
        small = AvailabilityScraper(
            self._make_live_config(max_requests_per_minute=2), transport=transport,
            utc_clock=clock.now_utc, monotonic_clock=clock.monotonic,
        )
        self.assertTrue(small.confirm_slot_live(24501, start, end).confirmed_bookable)

    def test_service_unavailable_retry_after_pauses_shared_reads(self) -> None:
        clock = FakeClock()
        replies = [
            HttpResponse(200, {"Content-Type": "application/json"}, self.cycle1_bytes),
            HttpResponse(503, {"Retry-After": "90"}, b""),
            HttpResponse(200, {"Content-Type": "application/json"}, self.cycle2_bytes),
        ]
        scraper = AvailabilityScraper(
            self._make_live_config(), transport=lambda *_: replies.pop(0),
            utc_clock=clock.now_utc, monotonic_clock=clock.monotonic,
        )
        baseline, _ = scraper.poll_live(rooms=self.rooms)
        with self.assertRaises(FetchError):
            scraper.poll_live(rooms=self.rooms)
        self.assertIs(scraper.last_good_snapshot, baseline)
        self.assertEqual(scraper.health().failed_reads_last_hour, 1)
        self.assertEqual(scraper.limiter.cooldown_remaining(), 90)
        clock.advance(89)
        start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        deferred = scraper.confirm_slot_live(24501, start, start + timedelta(minutes=30), rooms=self.rooms)
        self.assertEqual(deferred.status, "deferred")
        self.assertEqual(len(replies), 1)
        clock.advance(1)
        _, openings = scraper.poll_live(rooms=self.rooms)
        self.assertEqual(len(openings), 1)

    def test_http_429_respects_retry_after_and_keeps_request_counted(self) -> None:
        clock = FakeClock(monotonic_start=0.0)
        calls = 0

        # Seed a valid baseline first, then return 429 on subsequent fetches
        mode = {"value": "ok"}

        def fake_transport(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            nonlocal calls
            calls += 1
            if mode["value"] == "429_delta":
                return HttpResponse(status=429, headers={"Retry-After": "45"}, body=b"slow down")
            if mode["value"] == "429_date":
                return HttpResponse(
                    status=429,
                    headers={"Retry-After": "Tue, 10 Nov 2026 16:03:00 GMT"},
                    body=b"slow down",
                )
            if mode["value"] == "429_malformed":
                return HttpResponse(
                    status=429,
                    headers={"Retry-After": "definitely-invalid"},
                    body=b"slow down",
                )
            if url == LIVE_PAGE_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=self.html_bytes,
                )
            return HttpResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                body=self.cycle1_bytes,
            )

        scraper = AvailabilityScraper(
            self._make_live_config(default_retry_after_seconds=30.0),
            transport=fake_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )

        # Baseline poll consumes 2 requests
        baseline, _ = scraper.poll_live()
        baseline_checked_at = baseline.checked_at
        self.assertEqual(scraper.limiter.current_count(), 2)

        # Case 1: 429 with delta-seconds
        clock.advance(10.0)  # mono=10, utc=16:00:10Z
        mode["value"] = "429_delta"
        with self.assertRaises(RateLimitError) as ctx:
            scraper.poll_live()
        self.assertEqual(ctx.exception.retry_after_seconds, 45.0)
        # 429 request MUST remain counted in rolling minute (2 + 1 = 3)
        self.assertEqual(scraper.limiter.current_count(), 3)
        self.assertIs(scraper.last_good_snapshot, baseline)
        self.assertEqual(scraper.last_good_snapshot.checked_at, baseline_checked_at)
        self.assertEqual(scraper.health().in_cooldown_until_monotonic, 55.0)

        # Blocked during cooldown WITHOUT calling transport
        calls_before = calls
        clock.advance(20.0)  # mono=30 < 55
        with self.assertRaises(RateLimitError) as ctx_cool:
            scraper.poll_live()
        self.assertAlmostEqual(ctx_cool.exception.retry_after_seconds or 0.0, 25.0, places=6)
        self.assertEqual(calls, calls_before)

        # Case 2: Advance past cooldown (mono=60, utc=16:01:00Z), test HTTP-date Retry-After (120s)
        clock.advance(30.0)
        mode["value"] = "429_date"
        with self.assertRaises(RateLimitError) as ctx_date:
            scraper.poll_live()
        self.assertEqual(ctx_date.exception.retry_after_seconds, 120.0)
        # Baseline (t=0) expired at t=60; t=10 429 + t=60 429 remain counted (= 2)
        self.assertEqual(scraper.limiter.current_count(), 2)

        # Case 3: Advance past 120s cooldown (mono=180), test malformed Retry-After -> fallback 30s
        clock.advance(120.0)
        mode["value"] = "429_malformed"
        with self.assertRaises(RateLimitError) as ctx_bad:
            scraper.poll_live()
        self.assertEqual(ctx_bad.exception.retry_after_seconds, 30.0)
        self.assertEqual(scraper.limiter.current_count(), 1)
        self.assertEqual(scraper.last_good_snapshot.checked_at, baseline_checked_at)

        # Advance past fallback cooldown and confirm live polling recovers cleanly
        clock.advance(30.0)
        mode["value"] = "ok"
        recovered, _ = scraper.poll_live()
        self.assertGreater(recovered.checked_at, baseline_checked_at)

    def test_fail_closed_error_matrix_preserves_last_good_snapshot_and_ages_failures(self) -> None:
        clock = FakeClock(monotonic_start=100.0)
        scenario: dict[str, str] = {"mode": "ok"}
        max_bytes = len(self.html_bytes) + 100

        def fake_transport(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            m = scenario["mode"]
            if m == "redirect_302":
                return HttpResponse(
                    status=302,
                    headers={"Location": "https://sso.utdallas.edu/login"},
                    body=b"",
                )
            if m == "http_500":
                return HttpResponse(status=500, headers={"Content-Type": "text/plain"}, body=b"err")
            if m == "wrong_ct_page" and url == LIVE_PAGE_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/plain"},
                    body=self.html_bytes,
                )
            if m == "wrong_ct_slots" and url == LIVE_SLOTS_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=self.cycle1_bytes,
                )
            if m == "oversized" and url == LIVE_SLOTS_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=b"x" * (max_bytes + 1),
                )
            if m == "bad_slots_json" and url == LIVE_SLOTS_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=self.malformed_bytes,
                )
            if url == LIVE_PAGE_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=self.html_bytes,
                )
            return HttpResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                body=self.cycle1_bytes,
            )

        scraper = AvailabilityScraper(
            self._make_live_config(max_response_bytes=max_bytes),
            transport=fake_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )

        # Establish last_good_snapshot
        good_snap, _ = scraper.poll_live()
        good_checked_at = good_snap.checked_at

        error_cases = [
            ("redirect_302", RedirectError),
            ("http_500", FetchError),
            ("wrong_ct_page", FetchError),
            ("wrong_ct_slots", FetchError),
            ("oversized", FetchError),
            ("bad_slots_json", ValidationError),
        ]

        # Advance 100s between batches so limiter never interferes
        for idx, (mode_name, exc_cls) in enumerate(error_cases, start=1):
            clock.advance(65.0)
            scenario["mode"] = mode_name
            with self.subTest(mode=mode_name):
                with self.assertRaises(exc_cls):
                    scraper.poll_live()
                self.assertIs(scraper.last_good_snapshot, good_snap)
                self.assertEqual(scraper.last_good_snapshot.checked_at, good_checked_at)
                health = scraper.health()
                self.assertEqual(health.last_successful_read_at, good_checked_at)
                self.assertEqual(health.failed_reads_last_hour, idx)
                self.assertEqual(health.total_failed_reads, idx)
                self.assertEqual(health.last_error_type, exc_cls.__name__)

        # Verify 1-hour rolling failure aging (FR-14)
        # First failure occurred at mono = 100 + 65 = 165.0; last at 100 + 6*65 = 490.0.
        # Advance to 165.0 + 3600.0 = 3765.0 -> first failure ages out (5 left).
        clock.advance(3765.0 - clock.mono)
        self.assertEqual(scraper.health().failed_reads_last_hour, 5)
        self.assertEqual(scraper.health().total_failed_reads, 6)

        # Advance past last failure + 3600.0 (490.0 + 3600.0 = 4090.0) -> 0 failed in last hour.
        clock.advance(4090.0 - clock.mono)
        aged_health = scraper.health()
        self.assertEqual(aged_health.failed_reads_last_hour, 0)
        self.assertEqual(aged_health.total_failed_reads, 6)
        self.assertEqual(aged_health.last_successful_read_at, good_checked_at)

    def test_shared_confirm_slot_live_states_and_limiter_sharing(self) -> None:
        clock = FakeClock(monotonic_start=0.0)
        target_start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        target_end = datetime(2026, 11, 10, 10, 30, tzinfo=CST)
        missing_start = datetime(2026, 11, 10, 11, 30, tzinfo=CST)
        missing_end = datetime(2026, 11, 10, 12, 0, tzinfo=CST)

        transport_calls = 0
        slots_reply: dict[str, HttpResponse] = {
            "resp": HttpResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                body=self.cycle1_bytes,
            )
        }

        def fake_transport(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            nonlocal transport_calls
            transport_calls += 1
            if url == LIVE_PAGE_URL:
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=self.html_bytes,
                )
            return slots_reply["resp"]

        # Cap=5 with 3 reserved for scheduled polls -> non-poll confirm budget = 2
        limiter = RollingRateLimiter(
            max_requests_per_minute=5,
            clock=clock.monotonic,
            reserved_for_scheduled=3,
        )
        scraper = AvailabilityScraper(
            self._make_live_config(max_requests_per_minute=5),
            limiter=limiter,
            transport=fake_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )

        # Establish baseline snapshot via poll_live (consumes 2 of 5 tokens, 0 non-poll)
        baseline, _ = scraper.poll_live()
        baseline_checked_at = baseline.checked_at
        self.assertEqual(limiter.current_count(), 2)
        self.assertEqual(limiter.remaining("confirm"), 2)

        # 1. Confirm bookable slot (consumes 1st of 2 non-poll tokens)
        clock.advance(1.0)
        slots_reply["resp"] = HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=self.cycle2_bytes,
        )
        confirmed = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertEqual(
            confirmed,
            ConfirmationResult(
                room_id=24501,
                start=target_start,
                end=target_end,
                confirmed_bookable=True,
                status="confirmed",
                checked_at=clock.now_utc(),
                error_type=None,
            ),
        )
        self.assertEqual(limiter.current_count(), 3)
        # Confirmation must NOT overwrite last_good_snapshot
        self.assertIs(scraper.last_good_snapshot, baseline)
        self.assertEqual(scraper.last_good_snapshot.checked_at, baseline_checked_at)

        # Consume 2nd of 2 non-poll tokens -> non-poll budget exhausted while 1 poll slot stays reserved
        confirmed2 = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertTrue(confirmed2.confirmed_bookable)
        self.assertEqual(limiter.current_count(), 4)
        self.assertEqual(limiter.remaining("confirm"), 0)
        self.assertEqual(limiter.remaining("poll"), 1)

        # 2. 3rd confirmation MUST defer without transport call AND without polluting ReadHealth!
        calls_before_defer = transport_calls
        failures_before_defer = scraper.health().failed_reads_last_hour
        deferred = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertFalse(deferred.confirmed_bookable)
        self.assertEqual(deferred.status, "deferred")
        self.assertEqual(deferred.error_type, "RateLimitError")
        self.assertEqual(transport_calls, calls_before_defer)
        self.assertEqual(scraper.health().failed_reads_last_hour, failures_before_defer)

        # Advance 60s to clear rolling window, then test unavailable, missing, and error states
        clock.advance(65.0)

        # 3. Unavailable (slot booked/taken in cycle 1)
        slots_reply["resp"] = HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=self.cycle1_bytes,
        )
        unavail = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertFalse(unavail.confirmed_bookable)
        self.assertEqual(unavail.status, "unavailable")

        # 4. Missing (room 24502 11:30-12:00 vanished in cycle 2)
        slots_reply["resp"] = HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=self.cycle2_bytes,
        )
        missing = scraper.confirm_slot_live(24502, missing_start, missing_end, rooms=self.rooms)
        self.assertFalse(missing.confirmed_bookable)
        self.assertEqual(missing.status, "missing")

        # 5. Error (HTTP 302 redirect & malformed JSON fail closed with status="error")
        clock.advance(65.0)
        slots_reply["resp"] = HttpResponse(
            status=302,
            headers={"Location": "https://sso.utdallas.edu/login"},
            body=b"",
        )
        err_redirect = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertFalse(err_redirect.confirmed_bookable)
        self.assertEqual(err_redirect.status, "error")
        self.assertEqual(err_redirect.error_type, "RedirectError")

        clock.advance(65.0)
        slots_reply["resp"] = HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=self.malformed_bytes,
        )
        err_bad = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertFalse(err_bad.confirmed_bookable)
        self.assertEqual(err_bad.status, "error")
        self.assertEqual(err_bad.error_type, "ValidationError")

        # 6. Confirm without pre-supplied rooms fetches page + slots (2 tokens)
        clock.advance(65.0)
        slots_reply["resp"] = HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=self.cycle2_bytes,
        )
        confirmed_full = scraper.confirm_slot_live(24501, target_start, target_end)
        self.assertTrue(confirmed_full.confirmed_bookable)
        self.assertEqual(confirmed_full.status, "confirmed")
        self.assertEqual(limiter.current_count(), 2)

        # 7. Upstream HTTP 429 during confirm returns deferred, keeps 429 counted, sets cooldown, and records failure
        clock.advance(65.0)
        failures_before_429 = scraper.health().failed_reads_last_hour
        slots_reply["resp"] = HttpResponse(
            status=429,
            headers={"Retry-After": "25"},
            body=b"rate limited",
        )
        deferred_429 = scraper.confirm_slot_live(24501, target_start, target_end, rooms=self.rooms)
        self.assertFalse(deferred_429.confirmed_bookable)
        self.assertEqual(deferred_429.status, "deferred")
        self.assertEqual(deferred_429.error_type, "RateLimitError")
        self.assertEqual(limiter.current_count(), 1)
        self.assertGreater(limiter.cooldown_remaining(), 0.0)
        self.assertEqual(scraper.health().failed_reads_last_hour, failures_before_429 + 1)

        # last_good_snapshot stayed untouched through every confirmation path
        self.assertIs(scraper.last_good_snapshot, baseline)
        self.assertEqual(scraper.last_good_snapshot.checked_at, baseline_checked_at)

    def test_client_limiter_transport_and_prevalidation_regressions(self) -> None:
        clock = FakeClock(monotonic_start=0.0)

        # 1. Limiter with window_seconds < 60 is rejected by AvailabilityScraper
        short_limiter = RollingRateLimiter(20, window_seconds=30.0, clock=clock.monotonic)
        with self.assertRaises(ValidationError):
            AvailabilityScraper(self._make_live_config(), limiter=short_limiter)

        # 2. poll_live(rooms=...) succeeds at cap=1; poll_live() without rooms refuses
        #    without wasting token #1 when remaining == 1!
        transport_calls = 0

        def ok_transport(url: str, timeout: float, headers: Mapping[str, str]) -> HttpResponse:
            nonlocal transport_calls
            transport_calls += 1
            self.assertEqual(headers.get("Accept-Encoding"), "identity")
            if url.endswith("/grid"):
                return HttpResponse(
                    status=200,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    body=self.cycle1_bytes,
                )
            return HttpResponse(
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                body=self.html_bytes,
            )

        cap1_scraper = AvailabilityScraper(
            self._make_live_config(max_requests_per_minute=1),
            transport=ok_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )
        # Without rooms, needs 2 tokens -> must fail BEFORE wasting token #1 or calling transport!
        with self.assertRaises(RateLimitError):
            cap1_scraper.poll_live()
        self.assertEqual(transport_calls, 0)
        self.assertEqual(cap1_scraper.limiter.current_count(), 0)

        # With cached rooms, needs only 1 token -> succeeds cleanly at cap=1!
        snap, _ = cap1_scraper.poll_live(rooms=self.rooms)
        self.assertEqual(len(snap.slots), 5)
        self.assertEqual(transport_calls, 1)
        self.assertEqual(cap1_scraper.limiter.current_count(), 1)

        # 3. HTTP 429 Retry-After preserved even when HTTPError body read fails (IncompleteRead)
        class _BrokenBody429Handler(urllib.request.BaseHandler):
            handler_order = 100

            def https_open(self, req: urllib.request.Request) -> object:
                headers = Message()
                headers["Retry-After"] = "77"

                class _FailingBody:
                    def read(self, *args: object, **kwargs: object) -> bytes:
                        raise http.client.IncompleteRead(b"partial")

                    def close(self) -> None:
                        pass

                raise urllib.error.HTTPError(
                    req.full_url,
                    429,
                    "Too Many Requests",
                    headers,
                    _FailingBody(),  # type: ignore[arg-type]
                )

        opener_429 = urllib.request.OpenerDirector()
        opener_429.add_handler(_BrokenBody429Handler())
        transport_429 = _build_urllib_transport(opener_429, max_response_bytes=1024)
        scraper_429 = AvailabilityScraper(
            self._make_live_config(),
            transport=transport_429,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )
        with self.assertRaises(RateLimitError) as ctx_429:
            scraper_429.poll_live(rooms=self.rooms)
        self.assertTrue(ctx_429.exception.is_upstream_429)
        self.assertEqual(ctx_429.exception.retry_after_seconds, 77.0)
        self.assertEqual(scraper_429.limiter.cooldown_remaining(), 77.0)

        # 4. Duplicate Retry-After takes conservative max; conflicting Content-Type,
        #    non-identity Content-Encoding, non-UTF-8 charset, and truncated Content-Length fail closed
        dup_429_headers = Message()
        dup_429_headers.add_header("Retry-After", "15")
        dup_429_headers.add_header("Retry-After", "90")

        dup_ct_headers = Message()
        dup_ct_headers.add_header("Content-Type", "application/json")
        dup_ct_headers.add_header("Content-Type", "text/html")

        bad_responses = [
            (
                "dup_429",
                HttpResponse(status=429, headers=dup_429_headers, body=b""),  # type: ignore[arg-type]
                RateLimitError,
            ),
            (
                "dup_ct",
                HttpResponse(status=200, headers=dup_ct_headers, body=self.cycle1_bytes),  # type: ignore[arg-type]
                FetchError,
            ),
            (
                "gzip_encoding",
                HttpResponse(
                    status=200,
                    headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
                    body=self.cycle1_bytes,
                ),
                FetchError,
            ),
            (
                "latin1_charset",
                HttpResponse(
                    status=200,
                    headers={"Content-Type": "application/json; charset=latin-1"},
                    body=self.cycle1_bytes,
                ),
                FetchError,
            ),
            (
                "truncated_cl",
                HttpResponse(
                    status=200,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(self.cycle1_bytes) + 50),
                    },
                    body=self.cycle1_bytes,
                ),
                FetchError,
            ),
        ]
        for label, reply, expected_exc in bad_responses:
            with self.subTest(label=label):
                c = FakeClock(monotonic_start=0.0)
                s = AvailabilityScraper(
                    self._make_live_config(),
                    transport=lambda _u, _t, _h, r=reply: r,
                    utc_clock=c.now_utc,
                    monotonic_clock=c.monotonic,
                )
                with self.assertRaises(expected_exc) as ctx:
                    s.poll_live(rooms=self.rooms)
                if label == "dup_429":
                    self.assertEqual(ctx.exception.retry_after_seconds, 90.0)  # type: ignore[attr-defined]

        # Also exercise truncated Content-Length via _build_urllib_transport
        class _TruncatedHttpsHandler(urllib.request.BaseHandler):
            handler_order = 100

            def https_open(self, req: urllib.request.Request) -> object:
                headers = Message()
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = "100"
                resp = urllib.request.addinfourl(io.BytesIO(b"{}"), headers, req.full_url, code=200)
                resp.length = 98  # type: ignore[attr-defined]
                return resp

        opener_trunc = urllib.request.OpenerDirector()
        opener_trunc.add_handler(_TruncatedHttpsHandler())
        trunc_transport = _build_urllib_transport(opener_trunc, max_response_bytes=1024)
        with self.assertRaises(FetchError):
            trunc_transport(LIVE_SLOTS_URL, 5.0, {"Accept": "application/json"})

        # 5. Custom LiveSourceConfig.allowed_hosts works end-to-end in poll_live()
        custom_host = "libcal.staging.utdallas.edu"
        custom_html = (
            '<html><body><script>resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 6, '
            f'title: "Staging Room", url: "https://{custom_host}/space/24501"}});</script></body></html>'
        ).encode("utf-8")
        custom_slots = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 24501,
                        "start": "2026-11-10T10:00:00-06:00",
                        "end": "2026-11-10T10:30:00-06:00",
                    }
                ]
            }
        ).encode("utf-8")
        custom_cfg = LiveSourceConfig(
            enabled=True,
            library_approved=True,
            allowed_hosts=(custom_host,),
            page_url=f"https://{custom_host}/spaces",
            slots_url=f"https://{custom_host}/grid",
        )
        custom_scraper = AvailabilityScraper(
            custom_cfg,
            transport=lambda u, _t, _h: HttpResponse(
                status=200,
                headers={"Content-Type": "text/html" if u.endswith("/spaces") else "application/json"},
                body=custom_html if u.endswith("/spaces") else custom_slots,
            ),
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )
        custom_snap, _ = custom_scraper.poll_live()
        self.assertEqual(custom_snap.rooms[0].booking_url, f"https://{custom_host}/space/24501")

        # 6. Strict header & URL rejection
        for bad_hdr in (
            {"Host": "evil.example.com"},
            {"Connection": "keep-alive"},
            {"Content-Length": "0"},
            {"Transfer-Encoding": "chunked"},
            {"Accept-Encoding": "gzip"},
            {"Cookie2": "$Version=1"},
            {"X-Bad:Name": "ok"},
            {"X-Non-Ascii": "caf\u00e9"},
            {"X-Dup": "1", "x-dup": "2"},
        ):
            with self.subTest(bad_hdr=bad_hdr):
                with self.assertRaises(SourcePolicyError):
                    validate_request_headers(bad_hdr)

        for bad_url in (
            "https://libcal.utdallas.edu/caf\u00e9",
            "https://libcal.utdallas.edu/spaces#frag",
            "https://libcal.utdallas.edu:/spaces",
            "https://libcal.utdallas.edu/spaces;jsessionid=abc",
            "https://libcal.utdallas.edu/spaces?foo=1;token=secret",
            "https://libcal.utdallas.edu/spaces?phpsessid=abc",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(SourcePolicyError):
                    validate_live_url(bad_url, ("libcal.utdallas.edu",))

        # 7. confirm_slot_live pre-validation: empty rooms raises ValidationError without polluting
        #    ReadHealth; unknown/inactive room short-circuits with zero live calls!
        start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        end = datetime(2026, 11, 10, 10, 30, tzinfo=CST)
        called = False

        def _never_transport(u: str, t: float, h: Mapping[str, str]) -> HttpResponse:
            nonlocal called
            called = True
            raise AssertionError("Transport must not be called")

        pre_scraper = AvailabilityScraper(
            self._make_live_config(),
            transport=_never_transport,
            utc_clock=clock.now_utc,
            monotonic_clock=clock.monotonic,
        )
        with self.assertRaises(ValidationError):
            pre_scraper.confirm_slot_live(24501, start, end, rooms=[])
        self.assertEqual(pre_scraper.health().failed_reads_last_hour, 0)
        self.assertEqual(pre_scraper.health().total_failed_reads, 0)

        unknown_res = pre_scraper.confirm_slot_live(99999, start, end, rooms=self.rooms)
        self.assertFalse(unknown_res.confirmed_bookable)
        self.assertEqual(unknown_res.status, "missing")

        inactive_room = Room(
            24501,
            "Closed Room",
            6,
            3972,
            6673,
            "https://libcal.utdallas.edu/space/24501",
            active=False,
        )
        inactive_res = pre_scraper.confirm_slot_live(24501, start, end, rooms=[inactive_room])
        self.assertFalse(inactive_res.confirmed_bookable)
        self.assertEqual(inactive_res.status, "unavailable")
        self.assertFalse(called)
        self.assertEqual(pre_scraper.limiter.current_count(), 0)

        # 8. Regressive checked_at rejected while preserving last_good_snapshot
        reg_clock = FakeClock(monotonic_start=0.0)
        reg_scraper = AvailabilityScraper(
            utc_clock=reg_clock.now_utc,
            monotonic_clock=reg_clock.monotonic,
        )
        t_later = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        t_earlier = datetime(2026, 11, 10, 9, 50, tzinfo=CST)
        snap_later, _ = reg_scraper.load_fixture(self.html_text, self.cycle1_bytes, checked_at=t_later)
        with self.assertRaises(ValidationError):
            reg_scraper.load_fixture(self.html_text, self.cycle2_bytes, checked_at=t_earlier)
        self.assertIs(reg_scraper.last_good_snapshot, snap_later)
        self.assertEqual(reg_scraper.health().failed_reads_last_hour, 1)


class TestApprovedLibCalGrid(unittest.TestCase):
    first = date(2026, 11, 10)
    last = date(2026, 11, 17)

    def setUp(self) -> None:
        self.config = {
            "enabled": True,
            "library_approved": True,
            "page_url": LIVE_PAGE_URL,
            "slots_url": LIVE_SLOTS_URL,
            "slots_format": "libcal-grid",
            "expected_room_ids": (24501, 24502),
        }
        self.catalogue = b"""<script>
            resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 4,
                title: "Study Room A", url: "/space/24501"});
            resources.push({eid: 24502, lid: 3972, gid: 6673, capacity: 6,
                title: "Study Room B", url: "/space/24502"});
            </script>"""
        self.requests: list[urllib.request.Request] = []

    def opener_handler(self, response):
        requests = self.requests

        class InMemoryHTTPSHandler(urllib.request.BaseHandler):
            handler_order = 100

            def https_open(self, request: urllib.request.Request) -> object:
                requests.append(request)
                content_type, body, status = response(request)
                headers = Message()
                headers["Content-Type"] = content_type
                headers["Content-Length"] = str(len(body))
                reply = urllib.request.addinfourl(
                    io.BytesIO(body), headers, request.full_url, code=status,
                )
                reply.msg = "In-memory test response"
                return reply

        return InMemoryHTTPSHandler()

    def test_actual_transport_splits_eight_day_horizon_and_confirms_in_batches(self) -> None:
        confirmation = False

        def response(request):
            if request.full_url == LIVE_PAGE_URL:
                return "text/html", self.catalogue, 200
            form = parse_qs(request.data.decode("ascii"))
            day = form["start"][0]
            slots = [{
                "itemId": 24501 if day == self.first.isoformat() else 24502,
                "start": f"{day}T10:00:00-06:00",
                "end": f"{day}T10:30:00-06:00",
            }]
            if confirmation and day == self.last.isoformat():
                slots[0]["className"] = "s-lc-eq-checkout"
            return "application/json", json.dumps({"slots": slots}).encode(), 200

        client = AvailabilityScraper(LiveSourceConfig(**self.config), campus_tz=CST)
        client.opener.add_handler(self.opener_handler(response))
        snapshot, openings = client.poll_live(target_dates=(self.first, self.last))
        self.assertEqual(openings, ())
        self.assertEqual(len(snapshot.slots), 2)
        first_key, last_key = (slot.key for slot in snapshot.slots)
        confirmation = True
        self.assertEqual(
            client.confirm_slots_live((first_key, last_key), rooms=snapshot.rooms),
            {first_key},
        )
        self.assertIs(client.last_good_snapshot, snapshot)
        self.assertEqual(client.limiter.current_count(), 5)
        self.assertEqual([request.get_method() for request in self.requests], ["GET"] + ["POST"] * 4)
        for idx, request in enumerate(self.requests[1:]):
            self.assertEqual(request.full_url, LIVE_SLOTS_URL)
            self.assertEqual(request.get_header("Content-type"), "application/x-www-form-urlencoded")
            self.assertEqual(request.get_header("X-requested-with"), "XMLHttpRequest")
            self.assertNotIn("Cookie", request.headers)
            self.assertNotIn("Authorization", request.headers)
            start, end = (
                ("2026-11-10", "2026-11-17") if idx % 2 == 0 else ("2026-11-17", "2026-11-18")
            )
            self.assertEqual(parse_qs(request.data.decode("ascii")), {
                "lid": ["3972"], "gid": ["6673"], "eid": ["-1"],
                "seat": ["0"], "seatId": ["0"], "zone": ["0"],
                "pageIndex": ["0"], "pageSize": ["18"], "start": [start], "end": [end],
            })

    def test_route_inventory_and_operating_window_fail_closed(self) -> None:
        for overrides, error, request_count in (
            ({"library_approved": False}, SourcePolicyError, 0),
            ({"slots_url": LIVE_SLOTS_URL + "/pre-create"}, SourcePolicyError, 0),
            ({"slots_url": LIVE_SLOTS_URL + "?extra=1"}, SourcePolicyError, 0),
            ({"expected_room_ids": (24501,24502,24503)}, ValidationError, 1),
        ):
            with self.subTest(overrides=overrides):
                self.requests.clear()
                client = AvailabilityScraper(LiveSourceConfig(**(self.config | overrides)), campus_tz=CST)
                client.opener.add_handler(self.opener_handler(lambda _: ("text/html", self.catalogue, 200)))
                with self.assertRaises(error):
                    client.poll_live(target_dates=(self.first,))
                self.assertEqual(len(self.requests), request_count)
                self.assertIsNone(client.last_good_snapshot)

        self.requests.clear()

        def within_opening_hours() -> None:
            if self.requests:
                raise SourcePolicyError("Library closed during the cycle")

        client = AvailabilityScraper(
            LiveSourceConfig(**self.config), campus_tz=CST, before_request=within_opening_hours,
        )
        client.opener.add_handler(self.opener_handler(lambda _: ("text/html", self.catalogue, 200)))
        with self.assertRaises(SourcePolicyError):
            client.poll_live(target_dates=(self.first,))
        self.assertEqual(client.limiter.current_count(), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(client.last_good_snapshot)

    def test_collects_no_partial_snapshot_when_second_range_is_rate_limited(self) -> None:
        def response(request):
            if request.get_method() == "GET":
                return "text/html", self.catalogue, 200
            if len(self.requests) == 3:
                return "application/json", b"", 429
            return "application/json", b'{"slots":[]}', 200

        client = AvailabilityScraper(LiveSourceConfig(**self.config), campus_tz=CST)
        client.opener.add_handler(self.opener_handler(response))
        with self.assertRaises(RateLimitError) as raised:
            client.poll_live(target_dates=(self.first, self.last))
        self.assertTrue(raised.exception.is_upstream_429)
        self.assertIsNone(client.last_good_snapshot)
        self.assertGreater(client.limiter.cooldown_remaining(), 0)
        with self.assertRaises(RateLimitError):
            client.poll_live(target_dates=(self.first,))
        self.assertEqual(len(self.requests), 3)

    def test_out_of_bounds_grid_timestamp_records_failure_and_preserves_snapshot(self) -> None:
        payload = b'{"slots":[]}'
        rooms = parse_rooms_html(self.catalogue.decode("ascii"))
        client = AvailabilityScraper(
            LiveSourceConfig(**self.config),
            campus_tz=CST,
            grid_transport=lambda *_: HttpResponse(
                200, {"Content-Type": "application/json"}, payload,
            ),
        )
        previous, _ = client.poll_live(rooms=rooms, target_dates=(self.first,))
        payload = (
            b'{"slots":[{"itemId":24501,"start":"9999-12-31T23:30:00-06:00",'
            b'"end":"9999-12-31T23:59:00-06:00"}]}'
        )
        with self.assertRaises(ValidationError):
            client.poll_live(rooms=rooms, target_dates=(self.first,))
        self.assertIs(client.last_good_snapshot, previous)
        self.assertEqual(client.health().total_failed_reads, 1)

    def test_batch_confirmation_revalidates_a_cached_get_availability_response(self) -> None:
        slot = {
            "itemId": 24501,
            "start": "2026-11-10T10:00:00-06:00",
            "end": "2026-11-10T10:30:00-06:00",
        }
        stale_available_body = json.dumps({"slots": [slot]}).encode()
        origin_body = stale_available_body

        def get_through_cache(_url, _timeout, headers):
            return HttpResponse(
                200,
                {"Content-Type": "application/json"},
                origin_body if headers.get("Cache-Control") == "no-cache" else stale_available_body,
            )

        cfg = LiveSourceConfig(**(self.config | {"slots_format": "json-feed"}))
        client = AvailabilityScraper(cfg, transport=get_through_cache)
        rooms = parse_rooms_html(self.catalogue.decode("ascii"))
        snapshot, _ = client.poll_live(rooms=rooms)
        self.assertTrue(snapshot.slots[0].bookable)
        origin_body = json.dumps({"slots": [{**slot, "className": "s-lc-eq-checkout"}]}).encode()
        self.assertEqual(
            client.confirm_slots_live(
                (snapshot.slots[0].key,), rooms=rooms,
                headers={"cache-control": "max-age=300"},
            ),
            frozenset(),
        )

    def test_grid_post_sends_and_validates_referer_header(self) -> None:
        rooms = parse_rooms_html(self.catalogue.decode("ascii"))
        seen_headers: list[dict[str, str]] = []

        def grid_transport(url: str, timeout: float, headers: Mapping[str, str], body: bytes) -> HttpResponse:
            seen_headers.append(dict(headers))
            return HttpResponse(200, {"Content-Type": "application/json"}, b'{"slots":[]}')

        # 1. Uses configured page_url automatically as Referer on libcal-grid POST
        client_with_page = AvailabilityScraper(
            LiveSourceConfig(**self.config),
            campus_tz=CST,
            grid_transport=grid_transport,
        )
        client_with_page.poll_live(rooms=rooms, target_dates=(self.first,))
        self.assertEqual(seen_headers[-1]["Referer"], LIVE_PAGE_URL)

        # 2. Falls back to https://<host>/allspaces when page_url is None and rooms are passed directly
        cfg_no_page = dict(self.config)
        cfg_no_page["page_url"] = None
        client_no_page = AvailabilityScraper(
            LiveSourceConfig(**cfg_no_page),
            campus_tz=CST,
            grid_transport=grid_transport,
        )
        client_no_page.poll_live(rooms=rooms, target_dates=(self.first,))
        self.assertEqual(seen_headers[-1]["Referer"], "https://libcal.utdallas.edu/allspaces")

        # 3. Accepts valid same-host caller Referer (case-insensitive)
        client_no_page.poll_live(
            rooms=rooms,
            target_dates=(self.first,),
            headers={"referer": "https://libcal.utdallas.edu/spaces?lid=4255&gid=7112"},
        )
        self.assertEqual(
            seen_headers[-1]["referer"],
            "https://libcal.utdallas.edu/spaces?lid=4255&gid=7112",
        )

        # 4. Rejects invalid, HTTP, credentialed, or off-host caller Referer with SourcePolicyError
        calls_before = len(seen_headers)
        for bad_referer in (
            "https://evil.example.com/allspaces",
            "http://libcal.utdallas.edu/allspaces",
            "https://user:pass@libcal.utdallas.edu/allspaces",
            "https://libcal.utdallas.edu/allspaces?token=secret",
            "https://libcal.utdallas.edu/allspaces#frag",
            "not-a-url",
        ):
            with self.subTest(bad_referer=bad_referer):
                with self.assertRaises(SourcePolicyError):
                    client_with_page.poll_live(
                        rooms=rooms,
                        target_dates=(self.first,),
                        headers={"Referer": bad_referer},
                    )
        self.assertEqual(len(seen_headers), calls_before)

    def test_grid_ignore_unlisted_and_ignored_rooms_with_naive_local_timestamps(self) -> None:
        rooms = parse_rooms_html(self.catalogue.decode("ascii"))
        checked_at = datetime(2026, 12, 9, 13, 30, tzinfo=UTC)

        # Config validation: rejects non-grid formats, bools/dups/zeroes, and overlap with expected_room_ids
        for bad_cfg in (
            {"slots_format": "json-feed", "ignore_unlisted_grid_rooms": True},
            {"slots_format": "json-feed", "ignored_room_ids": (25205,)},
            {"ignore_unlisted_grid_rooms": "true"},
            {"ignored_room_ids": [25205]},
            {"ignored_room_ids": (True,)},
            {"ignored_room_ids": (0,)},
            {"ignored_room_ids": (25205, 25205)},
            {"ignored_room_ids": (24501, 25205)},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(ValidationError):
                    LiveSourceConfig(**(self.config | bad_cfg))

        # parse_slots_json rejects ignore_unknown_rooms / ignored_room_ids when grid_response=False or overlapping
        for bad_parse_kwargs in (
            {"grid_response": False, "ignore_unknown_rooms": True},
            {"grid_response": False, "ignored_room_ids": (25205,)},
            {"grid_response": True, "ignore_unknown_rooms": "yes"},
            {"grid_response": True, "ignored_room_ids": "25205"},
            {"grid_response": True, "ignored_room_ids": b"25205"},
            {"grid_response": True, "ignored_room_ids": (True,)},
            {"grid_response": True, "ignored_room_ids": (24501,)},
        ):
            with self.subTest(bad_parse_kwargs=bad_parse_kwargs):
                with self.assertRaises(ValidationError):
                    parse_slots_json(
                        '{"slots":[]}',
                        rooms,
                        checked_at=checked_at,
                        **bad_parse_kwargs,  # type: ignore[arg-type]
                    )

        # Malformed slots on ignored rooms STILL fail closed (end <= start, bad className, missing start)
        for bad_ignored_slot in (
            {
                "itemId": 25205,
                "start": "2026-12-09 10:00:00",
                "end": "2026-12-09 10:00:00",
            },
            {
                "itemId": 25207,
                "start": "2026-12-09 10:00:00",
                "end": "2026-12-09 10:30:00",
                "className": "   ",
            },
            {
                "itemId": 25199,
                "end": "2026-12-09 10:30:00",
            },
        ):
            with self.subTest(bad_ignored_slot=bad_ignored_slot):
                with self.assertRaises(ValidationError):
                    parse_slots_json(
                        json.dumps({"slots": [bad_ignored_slot]}),
                        rooms,
                        checked_at=checked_at,
                        default_tz=CST,
                        grid_response=True,
                        ignore_unknown_rooms=True,
                        ignored_room_ids=(25205, 25207, 25199, 25211),
                    )

        # End-to-end poll_live + confirm_slots_live filters out 25205, 25207, 25199, 25211
        # and parses offsetless Dallas timestamps with grid_naive_local=True.
        grid_payload = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 24501,
                        "start": "2026-12-09 07:30:00",
                        "end": "2026-12-09 08:00:00",
                    },
                    {
                        "itemId": 25205,
                        "start": "2026-12-09 07:30:00",
                        "end": "2026-12-09 08:00:00",
                    },
                    {
                        "itemId": 25207,
                        "start": "2026-12-09 08:00:00",
                        "end": "2026-12-09 08:30:00",
                        "className": "",
                    },
                    {
                        "itemId": 25199,
                        "start": "2026-12-09 08:30:00",
                        "end": "2026-12-09 09:00:00",
                    },
                    {
                        "itemId": 25211,
                        "start": "2026-12-09 09:00:00",
                        "end": "2026-12-09 09:30:00",
                        "className": "s-lc-eq-checkout",
                    },
                ]
            }
        ).encode("utf-8")

        grid_cfg = LiveSourceConfig(
            **(
                self.config
                | {
                    "grid_naive_local": True,
                    "ignore_unlisted_grid_rooms": True,
                    "ignored_room_ids": (25205, 25207, 25199, 25211),
                }
            )
        )
        scraper = AvailabilityScraper(
            grid_cfg,
            campus_tz=CST,
            grid_transport=lambda *_: HttpResponse(
                200, {"Content-Type": "application/json"}, grid_payload
            ),
        )
        snap, _ = scraper.poll_live(rooms=rooms, target_dates=(date(2026, 12, 9),))
        self.assertEqual([r.room_id for r in snap.rooms], [24501, 24502])
        self.assertEqual(len(snap.slots), 1)
        slot = snap.slots[0]
        self.assertEqual(slot.room_id, 24501)
        self.assertEqual(slot.start, datetime(2026, 12, 9, 7, 30, tzinfo=CST))
        self.assertEqual(slot.end, datetime(2026, 12, 9, 8, 0, tzinfo=CST))
        self.assertTrue(slot.bookable)
        self.assertEqual(scraper.confirm_slots_live((slot.key,), rooms=rooms), {slot.key})

    def test_grid_allow_known_room_toggles_handles_offline_and_reopened_rooms_and_rejects_unknowns(
        self,
    ) -> None:
        # Config validation for allow_known_room_toggles
        for bad_cfg in (
            {"allow_known_room_toggles": "true"},
            {"allow_known_room_toggles": 1},
            {"slots_format": "json-feed", "allow_known_room_toggles": True},
            {"expected_room_ids": (), "allow_known_room_toggles": True},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(ValidationError):
                    LiveSourceConfig(**(self.config | bad_cfg))

        toggle_cfg = LiveSourceConfig(
            **(
                self.config
                | {
                    "grid_naive_local": True,
                    "ignore_unlisted_grid_rooms": False,
                    "ignored_room_ids": (25205,),
                    "allow_known_room_toggles": True,
                }
            )
        )
        current_html = {"body": b""}
        current_grid = {"body": b""}
        scraper = AvailabilityScraper(
            toggle_cfg,
            campus_tz=CST,
            transport=lambda *_: HttpResponse(
                200, {"Content-Type": "text/html"}, current_html["body"]
            ),
            grid_transport=lambda *_: HttpResponse(
                200, {"Content-Type": "application/json"}, current_grid["body"]
            ),
        )

        # 1. Known room 24502 goes temporarily offline; grid still emits 24501, 24502, and 25205
        current_html["body"] = (
            b"<script>var resources=[];"
            b'resources.push({eid:24501,lid:3972,gid:6673,capacity:4,title:"Room 24501",url:"/space/24501"});'
            b"</script>"
        )
        current_grid["body"] = json.dumps({
            "slots": [
                {"itemId": 24501, "start": "2026-12-09 10:00:00", "end": "2026-12-09 10:30:00"},
                {
                    "itemId": 24502,
                    "start": "2026-12-09 10:00:00",
                    "end": "2026-12-09 10:30:00",
                    "className": "s-lc-eq-checkout",
                },
                {
                    "itemId": 25205,
                    "start": "2026-12-09 10:00:00",
                    "end": "2026-12-09 10:30:00",
                    "className": "s-lc-eq-checkout",
                },
            ]
        }).encode("utf-8")
        snap_reduced, _ = scraper.poll_live(target_dates=(date(2026, 12, 9),))
        self.assertEqual([r.room_id for r in snap_reduced.rooms], [24501])
        self.assertEqual([s.room_id for s in snap_reduced.slots], [24501])

        # 2. Previously ignored known room 25205 reopens alongside 24501 and 24502
        current_html["body"] = (
            b"<script>var resources=[];"
            b'resources.push({eid:24501,lid:3972,gid:6673,capacity:4,title:"Room 24501",url:"/space/24501"});'
            b'resources.push({eid:24502,lid:3972,gid:6673,capacity:6,title:"Room 24502",url:"/space/24502"});'
            b'resources.push({eid:25205,lid:3972,gid:6673,capacity:4,title:"Monarch",url:"/space/25205"});'
            b"</script>"
        )
        current_grid["body"] = json.dumps({
            "slots": [
                {"itemId": 24501, "start": "2026-12-09 10:00:00", "end": "2026-12-09 10:30:00"},
                {"itemId": 24502, "start": "2026-12-09 10:00:00", "end": "2026-12-09 10:30:00"},
                {"itemId": 25205, "start": "2026-12-09 10:00:00", "end": "2026-12-09 10:30:00"},
            ]
        }).encode("utf-8")
        snap_expanded, _ = scraper.poll_live(target_dates=(date(2026, 12, 9),))
        self.assertEqual([r.room_id for r in snap_expanded.rooms], [24501, 24502, 25205])
        self.assertEqual([s.room_id for s in snap_expanded.slots], [24501, 24502, 25205])

        # 3. Unknown room ID outside expected_room_ids | ignored_room_ids still fails closed
        current_grid["body"] = json.dumps({
            "slots": [
                {"itemId": 999999, "start": "2026-12-09 10:00:00", "end": "2026-12-09 10:30:00"},
            ]
        }).encode("utf-8")
        with self.assertRaises(ValidationError):
            scraper.poll_live(target_dates=(date(2026, 12, 9),))

        current_html["body"] = (
            b"<script>var resources=[];"
            b'resources.push({eid:999999,lid:3972,gid:6673,capacity:4,title:"Unknown",url:"/space/999999"});'
            b"</script>"
        )
        with self.assertRaises(ValidationError):
            scraper.poll_live(target_dates=(date(2026, 12, 9),))


class TestOfflineCli(unittest.TestCase):
    """Deterministic offline CLI and watch-service cycle import JSON output."""

    def test_cli_default_text_summary(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main([], stdout=stdout, stderr=stderr)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        output = stdout.getvalue()
        self.assertIn("Rooms (3):", output)
        self.assertIn("[24501]", output)
        self.assertIn("[24502]", output)
        self.assertIn("[26810]", output)
        self.assertIn("Observed Openings (unavailable -> available): 1", output)
        self.assertIn("https://libcal.utdallas.edu/space/24501", output)
        self.assertIn("ReadHealth:", output)
        self.assertIn("failed_reads_last_hour: 0", output)

    def test_cli_prototype_format_matches_cycle_import_schema(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main(["--format", "prototype"], stdout=stdout, stderr=stderr)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(set(payload.keys()), {"rooms", "slots"})
        self.assertEqual(len(payload["rooms"]), 3)
        self.assertEqual(len(payload["slots"]), 5)

        for room in payload["rooms"]:
            self.assertEqual(set(room.keys()), {"source_room_id", "name", "capacity", "active"})
        for slot in payload["slots"]:
            self.assertEqual(set(slot.keys()), {"room_id", "slot_start", "slot_end", "is_free"})

    def test_cli_json_format_and_rejects_malformed_fixtures(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main(["--format", "json"], stdout=stdout, stderr=stderr)
        self.assertEqual(exit_code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["mode"], "offline")
        self.assertEqual(report["cycles"], 2)
        self.assertEqual(len(report["openings"]), 1)
        self.assertEqual(report["health"]["failed_reads_last_hour"], 0)

        # Malformed fixture fails closed with exit code 1
        bad_out = io.StringIO()
        bad_err = io.StringIO()
        bad_code = cli.main(
            ["--slots", str(FIXTURES_DIR / "malformed_slots.json")],
            stdout=bad_out,
            stderr=bad_err,
        )
        self.assertEqual(bad_code, 1)
        self.assertIn("ValidationError", bad_err.getvalue())

    def test_cli_runs_cleanly_under_python_dash_s_subprocess(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", "-S", str(SPIKE_DIR / "cli.py"), "--format", "prototype"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload["rooms"]), 3)
        self.assertEqual(len(payload["slots"]), 5)

    def test_cli_rejects_invalid_checked_at_offset(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = cli.main(
            ["--checked-at", "2026-11-10T10:00:00-05:90"],
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("--checked-at", stderr.getvalue())

    def test_cli_non_utf8_file_and_extreme_checked_at_fail_cleanly_without_traceback(self) -> None:
        # Non-UTF-8 HTML fixture returns exit code 1 cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_html = Path(tmpdir) / "bad.html"
            bad_html.write_bytes(b"\xff\xfe\xfd")
            err = io.StringIO()
            code = cli.main(["--html", str(bad_html)], stdout=io.StringIO(), stderr=err)
            self.assertEqual(code, 1)
            self.assertIn("Failed to read HTML fixture", err.getvalue())

        # Extreme --checked-at overflows on cycle 2 (+60s) and returns exit code 2 cleanly
        overflow_err = io.StringIO()
        overflow_code = cli.main(
            ["--checked-at", "9999-12-31T23:59:30+00:00"],
            stdout=io.StringIO(),
            stderr=overflow_err,
        )
        self.assertEqual(overflow_code, 2)
        self.assertIn("overflowed", overflow_err.getvalue())


if __name__ == "__main__":
    unittest.main()
