"""SQLite persistence helpers for the local Study Room Sniper prototype."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
from typing import Iterator

from .campus_time import CAMPUS_ZONE, as_utc


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = PROJECT_ROOT / "migrations" / "001_initial_schema.sql"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "study-room-sniper.sqlite3"
ACTIVE_WATCH_LIMIT = 5


class ActiveWatchLimitReached(Exception):
    """Raised when a student already has the maximum number of active watches."""


_BUILDING_ZONE_RE = re.compile(r"\b(MC\s+\d+(?:\.\d+)?)\b")
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)
_CYCLE_STAMP_GLOB = "????-??-??T??:??:??.??????Z"


def _sort_instant(value: object) -> datetime:
    if not value:
        return _MIN_UTC
    try:
        return as_utc(str(value))
    except (TypeError, ValueError):
        return _MIN_UTC


def _latest_completed_at(connection: sqlite3.Connection) -> sqlite3.Row | None:
    # Use the completion index for normal cycle stamps and compare older formats
    # as Dallas-aware instants. Legacy rows are indexed separately.
    latest = connection.execute(
        f"""SELECT id, completed_at FROM read_cycles
            WHERE status = 'succeeded' AND completed_at GLOB '{_CYCLE_STAMP_GLOB}'
            ORDER BY completed_at DESC, id DESC LIMIT 1"""
    ).fetchone()
    if latest is not None and _sort_instant(latest["completed_at"]) == _MIN_UTC:
        candidates = connection.execute(
            "SELECT id, completed_at FROM read_cycles WHERE status = 'succeeded'"
        ).fetchall()
    else:
        candidates = connection.execute(
            f"""SELECT id, completed_at FROM read_cycles INDEXED BY idx_read_cycles_legacy_stamp
                WHERE status = 'succeeded'
                  AND (completed_at NOT GLOB '{_CYCLE_STAMP_GLOB}' OR completed_at IS NULL)"""
        ).fetchall()
        if latest is not None:
            candidates.append(latest)
    return max(candidates, key=lambda row: (_sort_instant(row["completed_at"]), row["id"]), default=None)


def _availability_revision(connection: sqlite3.Connection) -> dict[str, object]:
    row = _latest_completed_at(connection)
    if row is None:
        return {"checked_at": None, "revision": None, "is_live": False, "content_version": None}
    metadata = connection.execute(
        """SELECT l.read_cycle_id IS NOT NULL AS is_live, a.version
           FROM read_cycles c
           LEFT JOIN live_read_cycles l ON l.read_cycle_id = c.id
           LEFT JOIN availability_content a ON a.read_cycle_id = c.id
           WHERE c.id = ?""",
        (row["id"],),
    ).fetchone()
    return {
        "checked_at": row["completed_at"], "revision": row["id"],
        "is_live": bool(metadata["is_live"]), "content_version": metadata["version"],
    }


def _booking_url(source_room_id: str) -> str | None:
    if source_room_id and source_room_id.isascii() and source_room_id.isdigit():
        return f"https://libcal.utdallas.edu/space/{source_room_id}"
    return None


def _twelve_hour(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {dt.strftime('%p')}"


def _building_zone(room_name: str) -> str | None:
    match = _BUILDING_ZONE_RE.search(room_name)
    return match.group(1) if match is not None else None


def _room_catalogue(connection: sqlite3.Connection) -> list[dict[str, object]]:
    rows = connection.execute(
        """SELECT id, source_room_id, name, capacity
           FROM rooms
           WHERE active = 1
           ORDER BY name ASC, id ASC"""
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "source_room_id": row["source_room_id"],
            "name": row["name"],
            "capacity": int(row["capacity"]),
            "building_zone": _building_zone(row["name"]),
            "booking_url": _booking_url(row["source_room_id"]),
        }
        for row in rows
    ]


def database_path(path: str | os.PathLike[str] | None = None) -> str:
    """Return the configured database path, honoring the environment override."""
    selected = (
        path
        if path is not None and str(path) != ""
        else (
            os.environ.get("SRS_DATABASE")
            or os.environ.get("STUDY_ROOM_SNIPER_DB")
            or DEFAULT_DB_PATH
        )
    )
    return str(selected)


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open a configured connection with foreign keys and named-row access enabled."""
    db_path = database_path(path)
    if db_path != ":memory:":
        Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def initialize(path: str | os.PathLike[str] | None = None) -> str:
    """Create the database schema if needed and return the selected database path."""
    db_path = database_path(path)
    if not MIGRATION_PATH.is_file():
        raise FileNotFoundError(f"Initial database migration not found: {MIGRATION_PATH}")
    schema = MIGRATION_PATH.read_text(encoding="utf-8")
    with closing(connect(db_path)) as connection:
        connection.executescript(schema)
    return db_path


@contextmanager
def transaction(
    path: str | os.PathLike[str] | None = None,
    *,
    connection: sqlite3.Connection | None = None,
    immediate: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Run a transaction and commit on success or roll back on an exception.

    Pass an existing connection to compose a transaction with caller-owned work.
    Otherwise this helper opens and closes its own connection. ``BEGIN IMMEDIATE``
    serializes writes such as enforcing the per-student active-watch limit.
    """
    owns_connection = connection is None
    conn = connection if connection is not None else connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
    finally:
        if owns_connection:
            conn.close()


class Repository:
    """Small application repository backed by the local SQLite database."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = database_path(path)
        initialize(self.path)

    def get_or_create_student(self, netid: str, email: str) -> dict[str, object]:
        """Find a student by verified NetID or create/update their email."""
        with transaction(self.path) as conn:
            conn.execute(
                """INSERT INTO students (netid, email) VALUES (?, ?)
                   ON CONFLICT(netid) DO UPDATE SET email = excluded.email""",
                (netid, email),
            )
            row = conn.execute(
                "SELECT id, netid, email, created_at FROM students WHERE netid = ?",
                (netid,),
            ).fetchone()
            return dict(row)

    def find_student_id(self, netid: str) -> int | None:
        """Return the id for a NetID, or None if no such student exists."""
        with closing(connect(self.path)) as conn:
            row = conn.execute("SELECT id FROM students WHERE netid = ?", (netid,)).fetchone()
        return None if row is None else int(row["id"])

    def list_watches(self, student_id: int) -> list[dict[str, object]]:
        """Return only the given student's watches, newest first."""
        self.expire_due_watches()
        with closing(connect(self.path)) as conn:
            rows = conn.execute(
                """SELECT id, student_id, target_date, start_time, end_time,
                          min_group_size, email_enabled, push_enabled, status,
                          created_at, cancelled_at, expired_at
                   FROM watches WHERE student_id = ?
                   ORDER BY created_at DESC, id DESC""",
                (student_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def expire_due_watches(self) -> int:
        """Mark watches whose local date/time window has ended as expired."""
        now_local = datetime.now(CAMPUS_ZONE).strftime("%Y-%m-%d %H:%M")
        with transaction(self.path) as conn:
            cursor = conn.execute(
                """UPDATE watches
                   SET status = 'expired',
                       expired_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE status = 'active'
                     AND target_date || ' ' || end_time <= ?""",
                (now_local,),
            )
            return cursor.rowcount

    def create_watch(
        self,
        student_id: int,
        target_date: str,
        start_time: str,
        end_time: str,
        min_group_size: int,
    ) -> dict[str, object]:
        """Create an active email watch, enforcing the five-watch cap atomically."""
        with transaction(self.path) as conn:
            now_local = datetime.now(CAMPUS_ZONE).strftime("%Y-%m-%d %H:%M")
            conn.execute(
                """UPDATE watches
                   SET status = 'expired',
                       expired_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE student_id = ? AND status = 'active'
                     AND target_date || ' ' || end_time <= ?""",
                (student_id, now_local),
            )
            active_count = conn.execute(
                "SELECT COUNT(*) FROM watches WHERE student_id = ? AND status = 'active'",
                (student_id,),
            ).fetchone()[0]
            if active_count >= ACTIVE_WATCH_LIMIT:
                raise ActiveWatchLimitReached(
                    f"A student may have at most {ACTIVE_WATCH_LIMIT} active watches."
                )
            cursor = conn.execute(
                """INSERT INTO watches
                   (student_id, target_date, start_time, end_time, min_group_size,
                    email_enabled, status)
                   VALUES (?, ?, ?, ?, ?, 1, 'active')""",
                (student_id, target_date, start_time, end_time, min_group_size),
            )
            row = conn.execute(
                """SELECT id, student_id, target_date, start_time, end_time,
                          min_group_size, email_enabled, push_enabled, status,
                          created_at, cancelled_at, expired_at
                   FROM watches WHERE id = ?""",
                (cursor.lastrowid,),
            ).fetchone()
            return dict(row)

    def cancel_watch(self, student_id: int, watch_id: int) -> dict[str, object] | None:
        """Cancel an owned active watch and return it; return None if not owned/found."""
        now_local = datetime.now(CAMPUS_ZONE).strftime("%Y-%m-%d %H:%M")
        with transaction(self.path) as conn:
            conn.execute(
                """UPDATE watches
                   SET status = 'expired',
                       expired_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE id = ? AND student_id = ? AND status = 'active'
                     AND target_date || ' ' || end_time <= ?""",
                (watch_id, student_id, now_local),
            )
            cursor = conn.execute(
                """UPDATE watches
                   SET status = 'cancelled',
                       cancelled_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE id = ? AND student_id = ? AND status = 'active'""",
                (watch_id, student_id),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                """SELECT id, student_id, target_date, start_time, end_time,
                          min_group_size, email_enabled, push_enabled, status,
                          created_at, cancelled_at, expired_at
                   FROM watches WHERE id = ? AND student_id = ?""",
                (watch_id, student_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def mark_interrupted_live_cycles(self) -> None:
        """Close abandoned live cycles after acquiring exclusive worker ownership."""
        with transaction(self.path) as conn:
            conn.execute(
                """UPDATE read_cycles
                   SET status = 'failed', error_code = 'WorkerInterrupted',
                       completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE status = 'running' AND id IN (SELECT read_cycle_id FROM live_read_cycles)"""
            )

    def list_rooms(self) -> list[dict[str, object]]:
        """Return active rooms ordered by name with derived booking URLs."""
        with closing(connect(self.path)) as conn:
            return _room_catalogue(conn)

    def latest_availability_revision(self) -> dict[str, object]:
        """Read the latest successful cycle metadata without loading its slots."""
        with transaction(self.path, immediate=False) as conn:
            return _availability_revision(conn)

    def list_availability_page(self) -> dict[str, object]:
        """Return room inventory and openings from one read transaction."""
        return self.list_latest_available_slots(include_rooms=True)

    def list_latest_available_slots(
        self,
        *,
        target_date: str | None = None,
        min_capacity: int = 1,
        include_rooms: bool = False,
    ) -> dict[str, object]:
        """Return upcoming free slots in active rooms from the latest succeeded cycle."""
        # A live commit can prune the previous slot rows between these queries.
        with transaction(self.path, immediate=False) as conn:
            revision = _availability_revision(conn)
            if include_rooms:
                revision["rooms"] = _room_catalogue(conn)
            if revision["revision"] is None:
                return {**revision, "slots": []}
            rows = conn.execute(
                """SELECT s.room_id, r.source_room_id, r.name AS room_name, r.capacity,
                          s.slot_start, s.slot_end
                   FROM availability_slots s
                   JOIN rooms r ON r.id = s.room_id
                   WHERE s.read_cycle_id = ? AND r.capacity >= ?
                     AND s.is_free = 1
                     AND r.active = 1""",
                (revision["revision"], min_capacity),
            ).fetchall()

        utc_now = datetime.now(timezone.utc)
        matched: list[tuple[datetime, str, int, dict[str, object]]] = []
        for row in rows:
            capacity = int(row["capacity"])
            start_utc = as_utc(row["slot_start"])
            if start_utc <= utc_now:
                continue
            start_local = start_utc.astimezone(CAMPUS_ZONE)
            local_date = start_local.date().isoformat()
            if target_date is not None and local_date != target_date:
                continue
            end_local = as_utc(row["slot_end"]).astimezone(CAMPUS_ZONE)
            slot_dict: dict[str, object] = {
                "room_id": int(row["room_id"]),
                "source_room_id": row["source_room_id"],
                "room_name": row["room_name"],
                "capacity": capacity,
                "building_zone": _building_zone(row["room_name"]),
                "tz_label": start_local.tzname() or "CT",
                "slot_start": row["slot_start"],
                "slot_end": row["slot_end"],
                "local_date": local_date,
                "local_start": _twelve_hour(start_local),
                "local_end": _twelve_hour(end_local),
                "start_time_24": start_local.strftime("%H:%M"),
                "end_time_24": end_local.strftime("%H:%M"),
                "booking_url": _booking_url(row["source_room_id"]),
            }
            matched.append((start_utc, row["room_name"], int(row["room_id"]), slot_dict))

        matched.sort(key=lambda item: (item[0], item[1], item[2]))
        return {**revision, "slots": [item[3] for item in matched]}

    def list_watch_alerts(self, student_id: int) -> dict[int, list[dict[str, object]]]:
        """Return claimed alert items grouped by watch_id for the owning student."""
        with closing(connect(self.path)) as conn:
            rows = conn.execute(
                """SELECT ai.watch_id, r.source_room_id, r.name AS room_name, r.capacity,
                          ai.slot_start, ai.slot_end, ai.created_at AS emitted_at,
                          lrc.read_cycle_id IS NOT NULL AS is_live
                   FROM alert_items ai
                   JOIN alerts a ON a.id = ai.alert_id
                   LEFT JOIN live_read_cycles lrc ON lrc.read_cycle_id = a.read_cycle_id
                   JOIN watches w ON w.id = ai.watch_id
                   JOIN rooms r ON r.id = ai.room_id
                   WHERE w.student_id = ?
                     AND ai.state = 'claimed'
                   ORDER BY ai.watch_id ASC, ai.id ASC""",
                (student_id,),
            ).fetchall()

        grouped_items: dict[int, list[tuple[datetime, str, dict[str, object]]]] = {}
        for row in rows:
            watch_id = int(row["watch_id"])
            start_utc = as_utc(row["slot_start"])
            start_local = start_utc.astimezone(CAMPUS_ZONE)
            end_local = as_utc(row["slot_end"]).astimezone(CAMPUS_ZONE)
            item: dict[str, object] = {
                "watch_id": watch_id,
                "source_room_id": row["source_room_id"],
                "room_name": row["room_name"],
                "capacity": int(row["capacity"]),
                "building_zone": _building_zone(row["room_name"]),
                "tz_label": start_local.tzname() or "CT",
                "slot_start": row["slot_start"],
                "slot_end": row["slot_end"],
                "local_date": start_local.date().isoformat(),
                "local_start": _twelve_hour(start_local),
                "local_end": _twelve_hour(end_local),
                "start_time_24": start_local.strftime("%H:%M"),
                "end_time_24": end_local.strftime("%H:%M"),
                "booking_url": _booking_url(row["source_room_id"]),
                "emitted_at": row["emitted_at"],
                "is_live": bool(row["is_live"]),
            }
            grouped_items.setdefault(watch_id, []).append((start_utc, row["room_name"], item))

        return {
            watch_id: [entry[2] for entry in sorted(entries, key=lambda entry: (entry[0], entry[1]))]
            for watch_id, entries in grouped_items.items()
        }

    def health_summary(self) -> dict[str, object]:
        """Return minimal read-cycle health for the prototype operator page."""
        with transaction(self.path, immediate=False) as conn:
            succeeded_rows = conn.execute(
                """SELECT rc.id, rc.completed_at,
                          CASE WHEN lrc.read_cycle_id IS NOT NULL THEN 1 ELSE 0 END AS is_live
                   FROM read_cycles rc
                   LEFT JOIN live_read_cycles lrc ON lrc.read_cycle_id = rc.id
                   WHERE rc.status = 'succeeded'"""
            ).fetchall()
            latest_cycle = max(
                succeeded_rows,
                key=lambda row: (_sort_instant(row["completed_at"]), int(row["id"])),
                default=None,
            )
            succeeded_with_ts = [row for row in succeeded_rows if row["completed_at"] is not None]
            last_success_row = max(
                succeeded_with_ts,
                key=lambda row: (_sort_instant(row["completed_at"]), int(row["id"])),
                default=None,
            )
            last_live_success_row = max(
                (row for row in succeeded_with_ts if row["is_live"]),
                key=lambda row: (_sort_instant(row["completed_at"]), int(row["id"])),
                default=None,
            )
            active_rooms_count = int(
                conn.execute("SELECT COUNT(*) FROM rooms WHERE active = 1").fetchone()[0] or 0
            )
            if latest_cycle is not None:
                slot_rows = conn.execute(
                    """SELECT s.slot_start
                       FROM availability_slots s
                       JOIN rooms r ON r.id = s.room_id
                       WHERE s.read_cycle_id = ?
                         AND s.is_free = 1
                         AND r.active = 1""",
                    (int(latest_cycle["id"]),),
                ).fetchall()
            else:
                slot_rows = []
            recent = conn.execute(
                """SELECT
                     SUM(cycles.status = 'failed') AS failed_cycles,
                     COUNT(*) AS total_cycles,
                     SUM(cycles.status = 'failed' AND live.read_cycle_id IS NOT NULL) AS live_failures,
                     SUM(live.confirmation_failures) AS confirmation_failures
                   FROM read_cycles cycles
                   LEFT JOIN live_read_cycles live ON live.read_cycle_id = cycles.id
                   WHERE julianday(COALESCE(cycles.completed_at, cycles.started_at))
                       >= julianday('now', '-1 hour')"""
            ).fetchone()
            failed_rows = conn.execute(
                """SELECT rc.id, rc.error_code,
                          COALESCE(rc.completed_at, rc.started_at) AS event_at,
                          CASE WHEN lrc.read_cycle_id IS NOT NULL THEN 1 ELSE 0 END AS is_live
                   FROM read_cycles rc
                   LEFT JOIN live_read_cycles lrc ON lrc.read_cycle_id = rc.id
                   WHERE rc.status = 'failed'"""
            ).fetchall()
            last_error_row = max(
                failed_rows,
                key=lambda row: (_sort_instant(row["event_at"]), int(row["id"])),
                default=None,
            )
            last_live_error_row = max(
                (row for row in failed_rows if row["is_live"]),
                key=lambda row: (_sort_instant(row["event_at"]), int(row["id"])),
                default=None,
            )

        utc_now = datetime.now(timezone.utc)
        free_slots_count = sum(
            1 for row in slot_rows if as_utc(row["slot_start"]) > utc_now
        )
        return {
            "last_success_at": last_success_row["completed_at"] if last_success_row is not None else None,
            "latest_snapshot_at": latest_cycle["completed_at"] if latest_cycle is not None else None,
            "active_rooms_count": active_rooms_count,
            "free_slots_count": free_slots_count,
            "failed_last_hour": int(recent["failed_cycles"] or 0),
            "total_cycles_last_hour": int(recent["total_cycles"]),
            "last_live_success_at": (
                last_live_success_row["completed_at"] if last_live_success_row is not None else None
            ),
            "live_failures_last_hour": int(recent["live_failures"] or 0),
            "confirmation_failures_last_hour": int(recent["confirmation_failures"] or 0),
            "last_error_code": last_error_row["error_code"] if last_error_row is not None else None,
            "last_live_error_code": (
                last_live_error_row["error_code"] if last_live_error_row is not None else None
            ),
        }


def init_app(app: object) -> None:
    """Initialize the repository extension for a Flask application."""
    config = getattr(app, "config")
    config.setdefault("DATABASE", str(DEFAULT_DB_PATH))
    extensions = getattr(app, "extensions")
    extensions["db"] = Repository(config["DATABASE"])


def get_db() -> Repository:
    """Return the current Flask app's repository extension."""
    try:
        from flask import current_app
    except ImportError as exc:
        raise RuntimeError("Flask is required to use get_db()") from exc
    repository = current_app.extensions.get("db")
    if repository is None:
        raise RuntimeError("Database extension is not initialized; call db.init_app(app)")
    return repository

