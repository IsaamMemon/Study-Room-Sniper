"""Persist availability cycles, confirm live matches, and claim alert batches."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3
from typing import Any, Protocol, TextIO

from .alerts import ConsoleEmailSink, build_email
from .alerts.dispatcher import EmailMessage
from .availability import find_matches
from .availability.fixtures import load_cycle_snapshot
from .availability.reader import LiveAvailabilityReader, LiveConfirmation, LivePollDeferred, SlotKey, slot_key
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


def _existing_items(conn: sqlite3.Connection, watch_id: int) -> dict[SlotKey, sqlite3.Row]:
    # Older database rows may use a Dallas wall time or a different UTC offset.
    items = {}
    for row in conn.execute(
        """SELECT ai.id, r.source_room_id, ai.slot_start, ai.slot_end,
                  lrc.read_cycle_id IS NOT NULL AS is_live
           FROM alert_items ai
           JOIN rooms r ON r.id = ai.room_id
           JOIN alerts a ON a.id = ai.alert_id
           LEFT JOIN live_read_cycles lrc ON lrc.read_cycle_id = a.read_cycle_id
           WHERE ai.watch_id = ?""",
        (watch_id,),
    ):
        key = row["source_room_id"], utc_stamp(row["slot_start"]), utc_stamp(row["slot_end"])
        if key not in items or row["is_live"]:
            items[key] = row
    return items


def _unclaimed_matches(
    matches: list[dict[str, Any]], existing: dict[SlotKey, sqlite3.Row], *, is_live: bool
) -> list[dict[str, Any]]:
    result = []
    for match in matches:
        previous = existing.get(slot_key(match))
        if previous is None or (is_live and not previous["is_live"]):
            result.append(match)
    return result


def _candidates(
    conn: sqlite3.Connection,
    watches: list[dict[str, Any]],
    rooms: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    starts_after: datetime | None = None,
    is_live: bool = False,
) -> dict[int, list[dict[str, Any]]]:
    slots_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for slot in slots:
        start = as_utc(slot["slot_start"])
        if starts_after is not None and start <= starts_after:
            continue
        local_date = start.astimezone(CAMPUS_ZONE).date()
        slots_by_date[local_date.isoformat()].append(slot)
    candidates = {}
    for watch in watches:
        if not watch["email_enabled"]:
            continue
        matches = find_matches(watch, slots_by_date[watch["target_date"]], rooms)
        existing = _existing_items(conn, watch["id"]) if matches else {}
        candidates[watch["id"]] = _unclaimed_matches(matches, existing, is_live=is_live)
    return candidates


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
    *,
    is_live: bool = False,
) -> tuple[dict[int, AlertBatch], int]:
    grouped: dict[int, AlertBatch] = {}
    alert_ids: dict[int, int] = {}
    claimed_items = 0
    for watch in watches:
        watch_id = watch["id"]
        matches = candidates.get(watch_id, [])
        if not watch["email_enabled"] or not matches:
            continue
        existing = _existing_items(conn, watch_id)
        novel = _unclaimed_matches(matches, existing, is_live=is_live)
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
            previous = existing.get((room_id, start, end))
            if previous is None:
                conn.execute(
                    """INSERT INTO alert_items (alert_id, watch_id, room_id, slot_start, slot_end, state)
                       VALUES (?, ?, ?, ?, ?, 'claimed')""",
                    (alert_ids[student_id], watch_id, room_ids[room_id], start, end),
                )
            else:
                # A confirmed live opening replaces the sample claim for the same slot.
                conn.execute(
                    """UPDATE alert_items SET alert_id = ?, state = 'claimed',
                           created_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                       WHERE id = ?""",
                    (alert_ids[student_id], previous["id"]),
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
    starts_after: datetime | None = None,
) -> tuple[dict[int, AlertBatch], int, int]:
    # This revision follows what the availability page can display, independent
    # of the read timestamp, grid row ordering, and changes to already booked slots.
    inventory = sorted(
        (room["source_room_id"], room["name"], room["capacity"])
        for room in rooms if room["active"]
    )
    active_room_ids = {room_id for room_id, _, _ in inventory}
    openings = sorted(slot_key(slot) for slot in slots if slot["is_free"] and slot["room_id"] in active_room_ids)
    version = sha256(json.dumps([inventory, openings], separators=(",", ":")).encode()).hexdigest()
    with transaction(repo.path) as conn:
        room_ids = _save_snapshot(conn, cycle_id, rooms, slots)
        conn.execute(
            "INSERT INTO availability_content (read_cycle_id, version) VALUES (?, ?)", (cycle_id, version),
        )
        # Check watch status again after the network reads and claim under the same write lock.
        watches = _active_watches(conn)
        if candidates is None:
            candidates = _candidates(conn, watches, rooms, slots, starts_after=starts_after)
        if confirmation is not None:
            # A slot may start while confirmation runs or while SQLite is waiting on another writer.
            now = datetime.now(timezone.utc)
            eligible_keys = {key for key in confirmation.confirmed if as_utc(key[1]) > now}
            candidates = {
                watch_id: [match for match in matches if slot_key(match) in eligible_keys]
                for watch_id, matches in candidates.items()
            }
        grouped, claimed_items = _claim_matches(
            conn, cycle_id, watches, room_ids, candidates, is_live=confirmation is not None,
        )
        if confirmation is not None:
            conn.execute(
                """DELETE FROM availability_slots
                   WHERE read_cycle_id != ?
                     AND read_cycle_id IN (SELECT read_cycle_id FROM live_read_cycles)""",
                (cycle_id,),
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


def _simulate_dispatch(
    batches: dict[int, AlertBatch], sink: EmailSink | None, *, is_live: bool
) -> None:
    if sink is None:
        return
    for batch in batches.values():
        sink.send(build_email(batch.email, batch.slots.values(), is_live=is_live))


def run_fixture_cycle(
    repository: Repository | None = None, *, snapshot: TextIO | None = None
) -> dict[str, Any]:
    """Persist one offline snapshot, match watches, and print simulated email."""
    repo = repository or get_db()
    rooms, slots = load_cycle_snapshot(snapshot)
    repo.expire_due_watches()
    cycle_id = _start_cycle(repo, len(rooms))
    try:
        # The built-in demo uses current times, so skip slots that already
        # started. A saved snapshot is replayed as recorded, whatever its age.
        grouped, claimed_items, checked = _finish_cycle(
            repo,
            cycle_id,
            rooms,
            slots,
            starts_after=datetime.now(timezone.utc) if snapshot is None else None,
        )
    except Exception as exc:
        _fail_cycle(repo, cycle_id, exc)
        raise
    _simulate_dispatch(grouped, ConsoleEmailSink(), is_live=False)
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
    with closing(connect(repo.path)) as conn:
        watches = _active_watches(conn)
    today = datetime.now(CAMPUS_ZONE).date()
    latest = min(
        today + timedelta(days=7),
        max(today, max((date.fromisoformat(watch["target_date"]) for watch in watches), default=today)),
    )
    target_dates = tuple(today + timedelta(days=offset) for offset in range((latest - today).days + 1))
    reader.preflight(target_dates)
    cycle_id = _start_cycle(repo, reader.rooms_expected, live=True)
    try:
        snapshot = reader.read(target_dates)
        with closing(connect(repo.path)) as conn:
            candidates = _candidates(
                conn, watches, snapshot.rooms, snapshot.slots, starts_after=datetime.now(timezone.utc),
                is_live=True,
            )
        keys = {slot_key(match) for matches in candidates.values() for match in matches}
        confirmation = reader.confirm(snapshot, keys) if keys else LiveConfirmation(frozenset())
        withdrawn = confirmation.withdrawn_room_ids
        capacities = confirmation.capacities
        rooms = [room for room in snapshot.rooms if room["source_room_id"] not in withdrawn]
        slots = [
            {**slot, "is_free": False} if slot_key(slot) in confirmation.unavailable else slot
            for slot in snapshot.slots
            if slot["room_id"] not in withdrawn
        ]
        if any(capacities.get(room["source_room_id"], room["capacity"]) != room["capacity"] for room in rooms):
            rooms = [
                {**room, "capacity": capacities.get(room["source_room_id"], room["capacity"])}
                for room in rooms
            ]
            with closing(connect(repo.path)) as conn:
                candidates = _candidates(
                    conn, watches, rooms, slots, starts_after=datetime.now(timezone.utc), is_live=True,
                )
        grouped, claimed_items, _ = _finish_cycle(
            repo, cycle_id, rooms, slots,
            candidates=candidates, confirmation=confirmation,
        )
    except LivePollDeferred:
        # The catalogue cache can expire between preflight and starting the sweep.
        # This second admission check still runs before any requests.
        with transaction(repo.path) as conn:
            conn.execute("DELETE FROM read_cycles WHERE id = ?", (cycle_id,))
        raise
    except Exception as exc:
        _fail_cycle(repo, cycle_id, exc)
        raise
    _simulate_dispatch(grouped, sink, is_live=True)
    return {
        "cycle_id": cycle_id,
        "source": "live LibCal",
        "rooms_read": len(rooms),
        "slots_observed": len(slots),
        "active_watches_checked": len(watches),
        "candidate_slots": len(keys),
        "confirmed_slots": len(confirmation.confirmed),
        "confirmation_failures": confirmation.failures,
        "confirmation_error_code": confirmation.error_code,
        "alert_recipients": len(grouped),
        "watch_slot_items_claimed": claimed_items,
        "delivery": "simulated; nothing was emailed",
    }
