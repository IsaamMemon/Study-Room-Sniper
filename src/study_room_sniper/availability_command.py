"""Flask CLI for the configured, read-only availability worker."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
from time import monotonic, sleep
from typing import TextIO

import click
from flask import current_app
from flask.cli import with_appcontext

from .alerts import ConsoleEmailSink
from .campus_time import CAMPUS_ZONE
from .worker import RequestCheckpoint, is_open, parse_open_windows, run_worker, worker_lock


APPROVAL_REFERENCE_PLACEHOLDER = "REPLACE_WITH_LIBRARY_APPROVAL"


@click.command("availability-worker")
@click.option("--config", type=click.File("r", encoding="utf-8-sig"), required=True)
@click.option("--once", is_flag=True, help="Read one complete availability cycle.")
@click.option("--check", is_flag=True, help="Validate configuration without reading availability.")
@click.option(
    "--show-emails",
    is_flag=True,
    help="Write simulated alert emails to standard error during worker runs.",
)
@with_appcontext
def availability_worker(config: TextIO, once: bool, check: bool, show_emails: bool) -> None:
    """Run the configured library availability worker."""
    from study_room_libcal import (
        AvailabilityScraper,
        LiveSourceConfig,
        RateLimitError,
        RollingRateLimiter,
        ScraperError,
        SourcePolicyError,
    )

    from .availability.reader import LiveAvailabilityReader, LivePollDeferred
    from .cycles import run_live_cycle

    if once and check:
        raise click.UsageError("Choose either --once or --check")

    repository = current_app.extensions["db"]
    try:
        with config:
            settings = json.load(config)
        if not isinstance(settings, dict):
            raise ValueError("The worker configuration must be a JSON object")
        fields = {"approval_reference", "requests_per_minute", "interval_seconds", "open_windows", "sources"}
        if set(settings) != fields:
            raise ValueError(f"The worker configuration requires {', '.join(sorted(fields))}")
        reference = settings["approval_reference"]
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or (not check and reference.strip() == APPROVAL_REFERENCE_PLACEHOLDER)
        ):
            raise ValueError("Set approval_reference to the library's automation approval")
        capacity = settings["requests_per_minute"]
        if type(capacity) is not int or not 1 <= capacity <= 20:
            raise ValueError("requests_per_minute must be the approved limit, from 1 through 20")
        interval = settings["interval_seconds"]
        if type(interval) is not int or not 1 <= interval <= 120:
            raise ValueError("interval_seconds must be from 1 through 120")
        windows = parse_open_windows(settings["open_windows"])
        checkpoint: RequestCheckpoint | None = None

        def check_open_window() -> None:
            now = datetime.now(timezone.utc)
            if not is_open(windows, now):
                raise SourcePolicyError("The configured library opening interval has ended")
            if checkpoint is not None:
                checkpoint.defer_restart(now, 60.0)

        sources = settings["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError("sources must be a nonempty list of library-approved sources")
        source_fields = {"page_url", "slots_url", "slots_format", "room_ids"}
        optional_source_fields = {
            "grid_naive_local",
            "ignore_unlisted_grid_rooms",
            "ignored_room_ids",
            "allow_known_room_toggles",
        }
        allowed_source_fields = source_fields | optional_source_fields
        for source in sources:
            if not isinstance(source, dict) or not source_fields <= source.keys():
                raise ValueError("Each source requires page_url, slots_url, slots_format and room_ids")
            unknown_fields = source.keys() - allowed_source_fields
            if unknown_fields:
                raise ValueError(
                    f"Unsupported source configuration field(s): {', '.join(sorted(unknown_fields))}"
                )
        # A grid catalogue can need two reads to cover eight inclusive dates.
        required_for_discovery = sum(3 if source["slots_format"] == "libcal-grid" else 2 for source in sources)
        if capacity < required_for_discovery:
            raise ValueError("The approved request budget cannot cover a complete catalogue and grid sweep")
        required_for_confirmation = max(
            2 + (source.get("allow_known_room_toggles") is True)
            if source["slots_format"] == "libcal-grid" else 1
            for source in sources
        )
        can_wait_for_confirmation = False

        class WorkerRateLimiter(RollingRateLimiter):
            def acquire_or_raise(self, kind: str = "poll", *, min_capacity: int = 1) -> float:
                nonlocal can_wait_for_confirmation
                try:
                    return super().acquire_or_raise(kind, min_capacity=min_capacity)
                except RateLimitError as exc:
                    wait = exc.retry_after_seconds
                    if kind != "confirm" or not can_wait_for_confirmation or not wait or self.cooldown_remaining():
                        raise
                    now = datetime.now(timezone.utc)
                    resume_at = now + timedelta(seconds=wait)
                    if not any(window.start <= now and resume_at < window.end for window in windows):
                        raise
                    # A small cap may require discovery and confirmation in separate windows.
                    can_wait_for_confirmation = False
                    sleep(wait)
                    check_open_window()
                    return super().acquire_or_raise(kind, min_capacity=min_capacity)

        limiter = WorkerRateLimiter(
            capacity, reserved_for_scheduled=min(required_for_discovery, capacity - required_for_confirmation)
        )
        readers = []
        all_room_ids: set[int] = set()
        all_ignored_ids: set[int] = set()
        for source in sources:
            room_ids = source["room_ids"]
            if not isinstance(room_ids, list) or not room_ids or any(
                type(room_id) is not int or room_id < 1 for room_id in room_ids
            ):
                raise ValueError("Each source requires nonempty positive integer room_ids")
            unique_ids = set(room_ids)
            if len(unique_ids) != len(room_ids) or all_room_ids.intersection(unique_ids):
                raise ValueError("Each approved room ID must appear exactly once")
            all_room_ids.update(unique_ids)

            grid_naive_local = source.get("grid_naive_local", False)
            if type(grid_naive_local) is not bool:
                raise ValueError("grid_naive_local must be a boolean")

            ignore_unlisted_grid_rooms = source.get("ignore_unlisted_grid_rooms", False)
            if type(ignore_unlisted_grid_rooms) is not bool:
                raise ValueError("ignore_unlisted_grid_rooms must be a boolean")

            allow_known_room_toggles = source.get("allow_known_room_toggles", False)
            if type(allow_known_room_toggles) is not bool:
                raise ValueError("allow_known_room_toggles must be a boolean")

            if "ignored_room_ids" in source:
                raw_ignored = source["ignored_room_ids"]
                if not isinstance(raw_ignored, list) or any(
                    type(room_id) is not int or room_id < 1 for room_id in raw_ignored
                ):
                    raise ValueError("ignored_room_ids must be a list of positive integer room IDs")
                if len(set(raw_ignored)) != len(raw_ignored):
                    raise ValueError("ignored_room_ids must not contain duplicates")
                ignored_room_ids = tuple(raw_ignored)
            else:
                ignored_room_ids = ()

            if unique_ids.intersection(ignored_room_ids):
                raise ValueError("ignored_room_ids must be disjoint from room_ids")
            if all_room_ids.intersection(ignored_room_ids) or all_ignored_ids.intersection(
                unique_ids | set(ignored_room_ids)
            ):
                raise ValueError("Room and ignored_room_ids sets must be disjoint across sources")
            all_ignored_ids.update(ignored_room_ids)
            if source["slots_format"] != "libcal-grid" and (
                ignore_unlisted_grid_rooms or ignored_room_ids or allow_known_room_toggles
            ):
                raise ValueError(
                    "ignore_unlisted_grid_rooms, ignored_room_ids, and allow_known_room_toggles "
                    "require slots_format='libcal-grid'"
                )

            source_config = LiveSourceConfig(
                enabled=True,
                library_approved=True,
                page_url=source["page_url"],
                slots_url=source["slots_url"],
                slots_format=source["slots_format"],
                expected_room_ids=tuple(room_ids),
                max_requests_per_minute=capacity,
                grid_naive_local=grid_naive_local,
                ignore_unlisted_grid_rooms=ignore_unlisted_grid_rooms,
                ignored_room_ids=ignored_room_ids,
                allow_known_room_toggles=allow_known_room_toggles,
            )
            scraper = AvailabilityScraper(
                source_config,
                limiter=limiter,
                before_request=check_open_window,
                campus_tz=CAMPUS_ZONE,
            )
            scraper.validate_live_config()
            readers.append((scraper, len(room_ids)))

        reader = LiveAvailabilityReader(readers)
        if check:
            click.echo(f"Configuration valid for {len(all_room_ids)} rooms across {len(readers)} sources.")
            return

        def cycle() -> float | None:
            nonlocal can_wait_for_confirmation
            delay = limiter.cooldown_remaining()
            if delay > 0:
                if once:
                    raise click.ClickException(f"Availability read deferred for {delay:.0f} seconds")
                return delay
            can_wait_for_confirmation = capacity < required_for_discovery + required_for_confirmation
            started_at = monotonic()
            try:
                email_sink = ConsoleEmailSink(stream=sys.stderr) if show_emails else None
                result = run_live_cycle(repository, reader, sink=email_sink)
            except LivePollDeferred as exc:
                delay = exc.retry_after_seconds or interval
                if once:
                    raise click.ClickException(f"Availability read deferred for {delay:.0f} seconds") from exc
                return delay
            except (ScraperError, sqlite3.Error) as exc:
                # A busy database (for example a backup holding a lock) should
                # skip this cycle, not stop the worker.
                if once:
                    raise click.ClickException(type(exc).__name__) from exc
                click.echo(f"Availability cycle failed ({type(exc).__name__}).", err=True)
            else:
                click.echo(json.dumps({
                    **result,
                    "cycle_seconds": round(monotonic() - started_at, 3),
                    "requests_last_minute": limiter.current_count(),
                }))
            finally:
                checkpoint.defer_restart(datetime.now(timezone.utc), limiter.cooldown_remaining())
            return None

        with worker_lock(repository.path) as checkpoint:
            repository.mark_interrupted_live_cycles()
            restart_delay = checkpoint.remaining(datetime.now(timezone.utc))
            if restart_delay:
                limiter.apply_cooldown(restart_delay)
            run_worker(cycle, windows, interval, once=once)
    except (ScraperError, TypeError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
