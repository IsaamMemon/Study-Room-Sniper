# Availability worker

The Flask CLI includes an `availability-worker` command that runs the background reader inside the modular monolith (ADR-01, ADR-02, C3, C4, C6). One active worker holds an exclusive reader lock beside the shared SQLite store (S1), reads every configured room catalogue during library opening windows (FR-03), matches Active watches in Central time (UC-02, FR-04), performs a shared fresh confirmation read before claiming any slot (FR-05), and stores one durable claim per `(watch, room, slot_start, slot_end)` pair (FR-12, ADR-03).

If any partition fails transport or schema validation, the worker aborts the cycle and keeps the previous complete snapshot without advancing its completion timestamp (UC-02 turn 1a, FR-14). If a candidate slot fails confirmation or starts before commit, that item is suppressed so no false alert is produced (UC-02 turn 3a). By default `availability-worker` writes JSON cycle summaries to standard output; `--show-emails` prints console-simulated alert batches (`ConsoleEmailSink`) to standard error.

## Source configuration and inventory

Before running live reads, record the approved endpoints, room IDs, date horizon, operating hours and request rate confirmed with McDermott Library under [Q1, Q2 and Q4](elicitation/library-q1-q2-q4.md) (CON-02). QR-05 caps total library traffic at 20 requests per rolling 60 seconds across polls, retries and confirmations, and the worker accepts any lower rate set by the library (15 requests per rolling minute in the example file). Opening intervals must be ordered, non-overlapping ISO timestamps with explicit UTC offsets matching published building hours, finals schedules and holiday closures. [Library hours](https://library.utdallas.edu/about-the-library/contacts-hours-location/)

Reconciliation against `libcal.utdallas.edu` (`GET /allspaces`) on 9 December 2026 identified 16 published spaces across three public calendar partitions:

- **Group Study Rooms (`lid=3972`, `gid=6673` · 9 active rooms):** `25197` Bluebonnet (MC 3.618, 6 seats), `25203` Longhorn (MC 3.444, 4 seats), `25204` Mockingbird (MC 3.620, 6 seats), `25207` Prickly Pear (MC 2.520, 4 seats), `25212` Topaz (MC 3.236, 4 seats), `29701` Alamo (MC 3.442, 4 seats), `135764` Pinto (MC 3.614, 2 seats), `135766` Mesquite (MC 3.708, 8 seats) and `150306` Honeybee (MC 3.710, 8 seats).
- **Smart Rooms (`lid=4255`, `gid=7112` · 6 active rooms):** `25196` Smart Austin Room (MC 3.232, 10 seats), `25198` Smart Chili Room (MC 3.701, 4 seats), `25206` Smart Pecan Room (MC 2.514, 10 seats), `25209` Smart Rio Grande Room (MC 3.706, 10 seats), `26722` Smart Jalapeño Room (MC 3.602, 6 seats) and `26723` Smart Armadillo Room (MC 2.512, 10 seats).
- **Mindfulness (`lid=16674`, `gid=35207` · 1 active room):** `140582` Mindfulness (MC 2.518, 2 seats). Omit this third entry when restricting scope strictly to the 15 Group Study and Smart Room spaces from P1.

The public landing index lists 9 Group Study Rooms, 8 Smart Rooms and 1 One Button Studio, while `POST /spaces/availability/grid` also returns slot entries for three unpublished room IDs whose `/space/<eid>` pages report `"This resource is temporarily unavailable."`: `25205` (Monarch) under Group Study Rooms, plus `25199` (Purple Sage, One Button Studio, excluded by P1 scope) and `25211` (Smart Tejas Room) under Smart Rooms. Library staff can also toggle spaces online or offline during the day, as observed when `25207` (Prickly Pear) returned to service on 9 December 2026. Listing known offline IDs in `ignored_room_ids` with `allow_known_room_toggles` set to `true` and `ignore_unlisted_grid_rooms` set to `false` lets rooms within `room_ids ∪ ignored_room_ids` update `rooms.active` in SQLite without failing the cycle, while still failing closed on an empty catalogue, malformed slot data or an unexpected room ID outside that known set. [LibCal index](https://libcal.utdallas.edu/) · [All rooms](https://libcal.utdallas.edu/allspaces) · [Group calendar](https://libcal.utdallas.edu/spaces?gid=6673&lid=3972) · [Smart calendar](https://libcal.utdallas.edu/spaces?gid=7112&lid=4255) · [Mindfulness calendar](https://libcal.utdallas.edu/spaces?lid=16674&gid=35207)

Copy `availability-config.example.json` to the untracked `availability-config.json` file and set `approval_reference`, `requests_per_minute` and `open_windows`:

```json
{
  "approval_reference": "UT Dallas McDermott Library public LibCal read-only polling (local evaluation, <= 15 req/min)",
  "requests_per_minute": 15,
  "interval_seconds": 90,
  "open_windows": [
    {"opens": "2026-12-09T07:30:00-06:00", "closes": "2026-12-09T23:30:00-06:00"}
  ],
  "sources": [
    {
      "page_url": "https://libcal.utdallas.edu/spaces?lid=3972&gid=6673",
      "slots_url": "https://libcal.utdallas.edu/spaces/availability/grid",
      "slots_format": "libcal-grid",
      "grid_naive_local": true,
      "ignore_unlisted_grid_rooms": false,
      "allow_known_room_toggles": true,
      "ignored_room_ids": [25205],
      "room_ids": [25197, 25203, 25204, 25207, 25212, 29701, 135764, 135766, 150306]
    }
  ]
}
```

### Source formats and request budget

- **`json-feed`:** Sends anonymous `HTTPS GET` requests to an approved JSON feed returning `{"slots": [...]}` with integer `itemId`, offset-aware ISO `start` and `end`, and optional `className` (non-empty `className` marks an unavailable interval).
- **`libcal-grid`:** Sends read-only `POST /spaces/availability/grid` form reads with a validated same-host `Referer` header (CON-02). Each source checks its room catalogue against `room_ids` and queries only the active seven-day watch horizon (FR-01). `grid_naive_local: true` interprets offsetless grid wall times in `America/Chicago`. `LiveAvailabilityReader` caches validated catalogues for 15 minutes (900 s) to cut steady-state requests in half and clears the cache on any `ScraperError` or `ValidationError`.

Every outbound request passes through one shared `RollingRateLimiter` (ADR-02, QR-05), refuses HTTP `3xx` redirects, and writes `HTTP 429` `Retry-After` deadlines to disk so worker restarts preserve remaining cooldowns. Reaching the end of an opening window stops both scheduled polls and confirmations immediately.

## Running and monitoring the worker

Run these commands from the repository root after completing [One-time environment setup](../README.md#one-time-environment-setup):

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -m flask --app run.py availability-worker --config availability-config.json --check
.\.venv\Scripts\python -m flask --app run.py availability-worker --config availability-config.json --once --show-emails
.\.venv\Scripts\python -m flask --app run.py availability-worker --config availability-config.json --show-emails
```

```sh
# macOS / Linux
.venv/bin/python -m flask --app run.py availability-worker --config availability-config.json --check
.venv/bin/python -m flask --app run.py availability-worker --config availability-config.json --once --show-emails
.venv/bin/python -m flask --app run.py availability-worker --config availability-config.json --show-emails
```

`--check` validates configuration fields, URL policy, disjoint room lists and request-budget capacity without making network calls. `--once` runs a single read, match and confirmation cycle during an open interval. Running without `--once` polls continuously at `interval_seconds` across the configured opening windows. Operators can inspect the latest snapshot timestamp, active room count, upcoming free slot count, rolling one-hour read failures and confirmation failures at `/operator/health` without student personal data (UC-04, FR-14, QR-06, ADR-04). Keep `fixture-cycle` runs in a separate SQLite file (`SRS_DATABASE=src/instance/fixture.sqlite`) so replayed fixtures do not claim slots for live watches.

## Verification evidence

1. **Loopback HTTPS endurance run (FR-03, FR-05, FR-14, QR-05):** Over a simulated one-hour run against a local HTTPS server modeling 17 rooms across two partitions, the worker made 167 requests on a 90 s cadence, peaked at 6 requests per rolling minute, kept the last complete snapshot across an injected `HTTP 429` response, suppressed a slot withdrawn before confirmation, and recorded 17 unique alert claims.
2. **Captured public calendar replay (FR-04, FR-12):** All 1,808 dated intervals captured from the public calendars on 9 December 2026 (704 Group Study intervals across 8 rooms and 1,104 Smart Room intervals across 6 rooms) parsed through `study_room_libcal` and imported via the Flask CLI, producing 9 claims for an active test watch on the first cycle and 0 duplicates on the next cycle.
3. **Remaining campus gates:** Student NetID authentication (CON-01, Q3), real mail-service acceptance timing (QR-01) and written recurring polling terms (Q1, Q2, Q4) follow the acceptance checks in the [verification guide](verification.md). [Reservation policy](https://library.utdallas.edu/about-the-library/reserve-a-study-room/)
