"""Persist availability cycles, confirm live matches, and claim alert batches."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import sqlite3
from typing import Any, Protocol, TextIO

from .alerts import ConsoleEmailSink, build_email
from .alerts.dispatcher import EmailMessage
from .availability import find_matches
from .availability.fixtures import load_cycle_snapshot
from .availability.reader import LiveAvailabilityReader, LiveConfirmation, SlotKey, slot_key
from .campus_time import CAMPUS_ZONE, as_utc, utc_stamp
from .db import Repository, connect, get_db, transaction


class EmailSink(Protocol):
    def send(self, message: EmailMessage) -> str: ...


@dataclass
class AlertBatch:
    email: str
    slots: dict[SlotKey, dict[str, Any]] = field(default_factory=dict)


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _start_cycle(repo: Repository, rooms_expected: int, *, live: bool = False) -> int:
    with transaction(repo.path) as conn:
        cursor = conn.execute(
            """INSERT INTO read_cycles (started_at, status, rooms_expected)
               VALUES (?, 'running', ?)""",
            (_utc_timestamp(), rooms_expected),
        )
        cycle_id = int(cursor.lastrowid)
        if live:
            conn.execute("INSERT INTO live_read_cycles (read_cycle_id) VALUES (?)", (cycle_id,))
        return cycle_id


def _fail_cycle(repo: Repository, cycle_id: int, exc: Exception) -> None:
    with transaction(repo.path) as conn:
        conn.execute(
            """UPDATE read_cycles SET status = 'failed', completed_at = ?, error_code = ?
               WHERE id = ?""",
            (_utc_timestamp(), type(exc).__name__, cycle_id),
        )


def _active_watches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        """SELECT watches.*, students.email
           FROM watches JOIN students ON students.id = watches.student_id
           WHERE watches.status = 'active' AND watches.target_date || ' ' || watches.end_time > ?
           ORDER BY watches.id""",
        (datetime.now(CAMPUS_ZONE).strftime("%Y-%m-%d %H:%M"),),
    )]


def _unclaimed_matches(
    conn: sqlite3.Connection, watch_id: int, matches: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not matches:
        return []
    # Older database rows may use a Dallas wall time or a different UTC offset.
    claimed = {
        (row["source_room_id"], utc_stamp(row["slot_start"]), utc_stamp(row["slot_end"]))
        for row in conn.execute(
            """SELECT rooms.source_room_id, alert_items.slot_start, alert_items.slot_end
               FROM alert_items JOIN rooms ON rooms.id = alert_items.room_id
               WHERE alert_items.watch_id = ?""",
            (watch_id,),
        )
    }
    return [match for match in matches if slot_key(match) not in claimed]


def _candidates(
    conn: sqlite3.Connection,
    watches: list[dict[str, Any]],
    rooms: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    starts_after: datetime | None = None,
) -> dict[int, list[dict[str, Any]]]:
    slots_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for slot in slots:
        start = as_utc(slot["slot_start"])
        if starts_after is not None and start <= starts_after:
            continue
        local_date = start.astimezone(CAMPUS_ZONE).date()
        slots_by_date[local_date.isoformat()].append(slot)
    return {
        watch["id"]: _unclaimed_matches(
            conn, watch["id"], find_matches(watch, slots_by_date[watch["target_date"]], rooms)
        )
        for watch in watches if watch["email_enabled"]
    }


def _save_snapshot(
    conn: sqlite3.Connection, cycle_id: int, rooms: list[dict[str, Any]], slots: list[dict[str, Any]]
) -> dict[str, int]:
    room_ids = {}
    for room in rooms:
        conn.execute(
            """INSERT INTO rooms (source_room_id, name, capacity, active)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(source_room_id) DO UPDATE SET
                 name = excluded.name, capacity = excluded.capacity, active = excluded.active,
                 updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')""",
            (room["source_room_id"], room["name"], room["capacity"], int(room["active"])),
        )
        stored = conn.execute(
            "SELECT id FROM rooms WHERE source_room_id = ?", (room["source_room_id"],)
        ).fetchone()
        room_ids[room["source_room_id"]] = int(stored[0])

    # Historical alerts and snapshots still reference rooms omitted from the new catalogue.
    active_rooms = conn.execute("SELECT id, source_room_id FROM rooms WHERE active = 1").fetchall()
    conn.executemany(
        """UPDATE rooms
           SET active = 0, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
           WHERE id = ?""",
        ((room["id"],) for room in active_rooms if room["source_room_id"] not in room_ids),
    )

    conn.executemany(
        """INSERT INTO availability_slots (read_cycle_id, room_id, slot_start, slot_end, is_free)
           VALUES (?, ?, ?, ?, ?)""",
        (
            (cycle_id, room_ids[slot["room_id"]], slot["slot_start"], slot["slot_end"], int(slot["is_free"]))
            for slot in slots
        ),
    )
    return room_ids


def _claim_matches(
    conn: sqlite3.Connection,
    cycle_id: int,
    watches: list[dict[str, Any]],
    room_ids: dict[str, int],
    candidates: dict[int, list[dict[str, Any]]],
) -> tuple[dict[int, AlertBatch], int]:
    grouped: dict[int, AlertBatch] = {}
    alert_ids: dict[int, int] = {}
    claimed_items = 0
    for watch in watches:
        if not watch["email_enabled"]:
            continue
        watch_id = watch["id"]
        novel = _unclaimed_matches(conn, watch_id, candidates.get(watch_id, []))
        if not novel:
            continue
        student_id = watch["student_id"]
        if student_id not in alert_ids:
            inserted = conn.execute(
                "INSERT INTO alerts (student_id, read_cycle_id) VALUES (?, ?)", (student_id, cycle_id)
            )
            alert_ids[student_id] = int(inserted.lastrowid)
            grouped[student_id] = AlertBatch(watch["email"])

        for match in novel:
            room_id, start, end = slot_key(match)
            conn.execute(
                """INSERT INTO alert_items (alert_id, watch_id, room_id, slot_start, slot_end, state)
                   VALUES (?, ?, ?, ?, ?, 'claimed')""",
                (alert_ids[student_id], watch_id, room_ids[room_id], start, end),
            )
            grouped[student_id].slots.setdefault((room_id, start, end), match)
            claimed_items += 1
    return grouped, claimed_items


def _finish_cycle(
    repo: Repository,
    cycle_id: int,
    rooms: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    candidates: dict[int, list[dict[str, Any]]] | None = None,
    confirmation: LiveConfirmation | None = None,
) -> tuple[dict[int, AlertBatch], int, int]:
    with transaction(repo.path) as conn:
        room_ids = _save_snapshot(conn, cycle_id, rooms, slots)
        # Check watch status again after the network reads and claim under the same write lock.
        watches = _active_watches(conn)
        if candidates is None:
            candidates = _candidates(conn, watches, rooms, slots)
        if confirmation is not None:
            # A slot may start while confirmation runs or while SQLite is waiting on another writer.
            now = datetime.now(timezone.utc)
            eligible_keys = {key for key in confirmation.confirmed if as_utc(key[1]) > now}
            candidates = {
                watch_id: [match for match in matches if slot_key(match) in eligible_keys]
                for watch_id, matches in candidates.items()
            }
        grouped, claimed_items = _claim_matches(conn, cycle_id, watches, room_ids, candidates)
        if confirmation is not None:
            prior_live = conn.execute(
                """SELECT read_cycles.id, read_cycles.completed_at
                   FROM read_cycles
                   JOIN live_read_cycles ON live_read_cycles.read_cycle_id = read_cycles.id
                   WHERE read_cycles.status = 'succeeded'"""
            ).fetchall()
            if prior_live:
                latest_live = max(
                    prior_live,
                    key=lambda row: (
                        as_utc(row["completed_at"])
                        if row["completed_at"]
                        else datetime.min.replace(tzinfo=timezone.utc),
                        int(row["id"]),
                    ),
                )
                conn.execute(
                    "DELETE FROM availability_slots WHERE read_cycle_id = ?",
                    (int(latest_live["id"]),),
                )
            conn.execute(
                """UPDATE live_read_cycles SET confirmation_failures = ?, confirmation_error_code = ?
                   WHERE read_cycle_id = ?""",
                (confirmation.failures, confirmation.error_code, cycle_id),
            )
        conn.execute(
            """UPDATE read_cycles SET status = 'succeeded', completed_at = ?, rooms_read = ?
               WHERE id = ?""",
            (_utc_timestamp(), len(rooms), cycle_id),
        )
    return grouped, claimed_items, len(watches)


def _simulate_dispatch(batches: dict[int, AlertBatch], sink: EmailSink | None) -> None:
    for batch in batches.values():
        message = build_email(batch.email, batch.slots.values())
        if sink is not None:
            sink.send(message)


def run_fixture_cycle(
    repository: Repository | None = None, *, snapshot: TextIO | None = None
) -> dict[str, Any]:
    """Persist one offline snapshot, match watches, and print simulated email."""
    repo = repository or get_db()
    rooms, slots = load_cycle_snapshot(snapshot)
    repo.expire_due_watches()
    cycle_id = _start_cycle(repo, len(rooms))
    try:
        grouped, claimed_items, checked = _finish_cycle(repo, cycle_id, rooms, slots)
    except Exception as exc:
        _fail_cycle(repo, cycle_id, exc)
        raise
    _simulate_dispatch(grouped, ConsoleEmailSink())
    return {
        "cycle_id": cycle_id,
        "source": "synthetic fixture" if snapshot is None else "saved S-01 snapshot",
        "rooms_read": len(rooms),
        "slots_observed": len(slots),
        "active_watches_checked": checked,
        "alert_recipients": len(grouped),
        "watch_slot_items_claimed": claimed_items,
        "delivery": "simulated; nothing was emailed",
    }


def run_live_cycle(
    repository: Repository, reader: LiveAvailabilityReader, *, sink: EmailSink | None = None
) -> dict[str, Any]:
    """Read LibCal, confirm novel matches, then persist and simulate alert batches."""
    repo = repository
    repo.expire_due_watches()
    cycle_id = _start_cycle(repo, reader.rooms_expected, live=True)
    try:
        with closing(connect(repo.path)) as conn:
            watches = _active_watches(conn)
        today = datetime.now(CAMPUS_ZONE).date()
        latest = min(
            today + timedelta(days=7),
            max(today, max((date.fromisoformat(watch["target_date"]) for watch in watches), default=today)),
        )
        target_dates = tuple(today + timedelta(days=offset) for offset in range((latest - today).days + 1))
        snapshot = reader.read(target_dates)
        with closing(connect(repo.path)) as conn:
            candidates = _candidates(
                conn, watches, snapshot.rooms, snapshot.slots, starts_after=datetime.now(timezone.utc)
            )
        keys = {slot_key(match) for matches in candidates.values() for match in matches}
        confirmation = reader.confirm(snapshot, keys) if keys else LiveConfirmation(frozenset())
        grouped, claimed_items, _ = _finish_cycle(
            repo, cycle_id, snapshot.rooms, snapshot.slots,
            candidates=candidates, confirmation=confirmation,
        )
    except Exception as exc:
        _fail_cycle(repo, cycle_id, exc)
        raise
    _simulate_dispatch(grouped, sink)
    return {
        "cycle_id": cycle_id,
        "source": "live LibCal",
        "rooms_read": len(snapshot.rooms),
        "slots_observed": len(snapshot.slots),
        "active_watches_checked": len(watches),
        "candidate_slots": len(keys),
        "confirmed_slots": len(confirmation.confirmed),
        "confirmation_failures": confirmation.failures,
        "confirmation_error_code": confirmation.error_code,
        "alert_recipients": len(grouped),
        "watch_slot_items_claimed": claimed_items,
        "delivery": "simulated; nothing was emailed",
    }
