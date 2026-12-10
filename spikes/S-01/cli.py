"""Deterministic offline CLI for the S-01 McDermott LibCal availability scraper.

Runs strictly offline against saved fixture files by default (never initiates
live network calls). Supports human-readable text output, full structured JSON,
and ``--format prototype`` for watch-service cycle import payloads.

Python 3.11 standard library only (compatible with ``python -S`` on Windows).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import TextIO

_SPIKE_DIR = Path(__file__).resolve().parent
_SRC = _SPIKE_DIR.parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from study_room_libcal.client import AvailabilityScraper
from study_room_libcal.models import (
    AvailabilitySnapshot,
    LiveSourceConfig,
    ReadHealth,
    ScraperError,
    SlotOpening,
    ValidationError,
    _parse_iso_datetime,
)


DEFAULT_FIXTURES_DIR: Path = _SPIKE_DIR / "fixtures"
DEFAULT_HTML_FIXTURE: Path = DEFAULT_FIXTURES_DIR / "public_rooms_page.html"
DEFAULT_SLOTS_FIXTURES: tuple[Path, ...] = (
    DEFAULT_FIXTURES_DIR / "slots_cycle_1.json",
    DEFAULT_FIXTURES_DIR / "slots_cycle_2.json",
)
DEFAULT_BASE_CHECKED_AT: datetime = datetime(2026, 11, 10, 16, 0, 0, tzinfo=timezone.utc)
DEFAULT_CYCLE_STEP_SECONDS: int = 60


def _write_line(stream: TextIO, text: str) -> None:
    line = text + "\n"
    try:
        stream.write(line)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        safe = line.encode(encoding, errors="replace").decode(encoding, errors="replace")
        stream.write(safe)


def _parse_checked_at(raw: str | None) -> datetime:
    return DEFAULT_BASE_CHECKED_AT if raw is None else _parse_iso_datetime(raw, "--checked-at")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="Replay saved LibCal fixtures.",
        epilog="Use Flask's availability-worker command for an approved live source.",
    )
    parser.add_argument(
        "--html",
        type=Path,
        default=DEFAULT_HTML_FIXTURE,
        help="Path to saved LibCal public room HTML fixture.",
    )
    parser.add_argument(
        "--slots",
        action="extend",
        nargs="+",
        type=Path,
        default=None,
        help="One or more saved LibCal slots JSON fixtures representing consecutive cycles.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "prototype"),
        default="text",
        help=(
            "Output format: 'text' (default summary), 'json' (full structured report), "
            "or 'prototype' (watch-service cycle import rooms/slots JSON)."
        ),
    )
    parser.add_argument(
        "--source-id",
        default="fixture",
        help="Source identifier recorded on parsed snapshots (default: fixture).",
    )
    parser.add_argument(
        "--checked-at",
        default=None,
        help=(
            "Optional offset-aware ISO-8601 timestamp for cycle 1 "
            "(subsequent cycles advance by 60s for deterministic output)."
        ),
    )
    return parser


def _format_text_report(
    snapshot: AvailabilitySnapshot,
    all_openings: Sequence[SlotOpening],
    health: ReadHealth,
    cycle_count: int,
) -> str:
    lines: list[str] = [
        f"S-01 Offline LibCal Availability Summary (cycles={cycle_count}, source={snapshot.source_id})",
        f"Checked at: {snapshot.checked_at.isoformat()}",
        "",
        f"Rooms ({len(snapshot.rooms)}):",
    ]
    for room in snapshot.rooms:
        lines.append(
            f"  - [{room.room_id}] {room.name} "
            f"(capacity={room.capacity}, lid={room.lid}, gid={room.gid}) -> {room.booking_url}"
        )

    lines.append("")
    lines.append(f"Latest Cycle Slots ({len(snapshot.slots)}):")
    for slot in snapshot.slots:
        status = "bookable" if slot.bookable else f"unavailable ({slot.raw_class_name})"
        lines.append(
            f"  - room {slot.room_id} ({slot.room_name}): "
            f"{slot.start.isoformat()} .. {slot.end.isoformat()} -> {status}"
        )

    lines.append("")
    lines.append(f"Observed Openings (unavailable -> available): {len(all_openings)}")
    if all_openings:
        for opening in all_openings:
            lines.append(
                f"  - room {opening.room_id} ({opening.room_name}, cap={opening.capacity}): "
                f"{opening.start.isoformat()} .. {opening.end.isoformat()} -> {opening.booking_url}"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("ReadHealth:")
    lines.append(
        f"  last_successful_read_at: "
        f"{health.last_successful_read_at.isoformat() if health.last_successful_read_at else 'None'}"
    )
    lines.append(f"  failed_reads_last_hour: {health.failed_reads_last_hour}")
    lines.append(f"  total_successful_reads: {health.total_successful_reads}")
    lines.append(f"  total_failed_reads: {health.total_failed_reads}")
    lines.append(f"  last_error_type: {health.last_error_type}")
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        base_checked_at = _parse_checked_at(args.checked_at)
    except ValidationError as exc:
        _write_line(err, f"Error: {exc}")
        return 2

    html_path: Path = args.html
    slots_paths: list[Path] = (
        list(args.slots) if args.slots is not None else list(DEFAULT_SLOTS_FIXTURES)
    )

    try:
        html_text = html_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _write_line(err, f"Failed to read HTML fixture {html_path}: {exc}")
        return 1

    monotonic_time = 0.0

    def _deterministic_monotonic() -> float:
        return monotonic_time

    scraper = AvailabilityScraper(
        LiveSourceConfig(enabled=False, library_approved=False),
        monotonic_clock=_deterministic_monotonic,
    )

    latest_snapshot: AvailabilitySnapshot | None = None
    all_openings: list[SlotOpening] = []

    for index, slots_path in enumerate(slots_paths):
        monotonic_time = float(index * DEFAULT_CYCLE_STEP_SECONDS)
        try:
            cycle_checked_at = base_checked_at + timedelta(
                seconds=index * DEFAULT_CYCLE_STEP_SECONDS
            )
        except OverflowError as exc:
            _write_line(
                err,
                f"Error: --checked-at overflowed datetime range on cycle {index + 1}: {exc}",
            )
            return 2
        try:
            slots_bytes = slots_path.read_bytes()
        except (OSError, UnicodeDecodeError) as exc:
            _write_line(err, f"Failed to read slots fixture {slots_path}: {exc}")
            return 1

        try:
            snapshot, openings = scraper.load_fixture(
                html_text,
                slots_bytes,
                source_id=args.source_id,
                checked_at=cycle_checked_at,
            )
        except ScraperError as exc:
            health = scraper.health()
            _write_line(
                err,
                f"Failed to parse fixture cycle {index + 1} ({slots_path}): "
                f"{type(exc).__name__}: {exc} "
                f"(failed_reads_last_hour={health.failed_reads_last_hour})",
            )
            return 1

        latest_snapshot = snapshot
        all_openings.extend(openings)

    assert latest_snapshot is not None
    health = scraper.health()

    if args.format == "prototype":
        _write_line(out, json.dumps(latest_snapshot.to_prototype_payload(), indent=2))
    elif args.format == "json":
        report = {
            "mode": "offline",
            "cycles": len(slots_paths),
            "snapshot": latest_snapshot.to_dict(),
            "openings": [opening.to_dict() for opening in all_openings],
            "health": health.to_dict(),
        }
        _write_line(out, json.dumps(report, indent=2))
    else:
        _write_line(
            out,
            _format_text_report(
                latest_snapshot,
                all_openings,
                health,
                cycle_count=len(slots_paths),
            ),
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
