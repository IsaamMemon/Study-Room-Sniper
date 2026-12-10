# Availability Reader and Background Worker (`C3`, `C4`, `C6`)

In accordance with `ADR-01` and `ADR-02`, the Flask application executes availability polling through a dedicated CLI entry point (`availability-worker`) that coordinates with the web interface over a shared transactional SQLite store (`S1`). Specifically, a single active worker acquires an exclusive database reader lock, sweeps all configured room catalogues during library opening hours (`FR-03`), evaluates active Central Time watches (`UC-02`, `FR-04`), performs a coalesced pre-alert confirmation read (`FR-05`), and records one durable claim per `(watch, room, slot_start, slot_end)` tuple (`FR-12`, `ADR-03`).

If any catalogue or slot read fails validation, the reader discards the partial cycle and preserves the preceding complete snapshot without advancing its completion timestamp; similarly, if a candidate slot fails confirmation, the affected alert item is suppressed so that no false notification is dispatched (`UC-02` Alternate Turns 1a and 3a). By default, `availability-worker` writes structured JSON cycle telemetry to `stdout`, whereas supplying `--show-emails` directs console-simulated notifications (`ConsoleEmailSink`) to `stderr`.

## Source Configuration and Inventory Reconciliation

Before enabling automated live reads, configure the approved catalogue URLs, room identifiers, date horizon, operating intervals, and request cap established with McDermott Library under [Q1, Q2, and Q4](elicitation/library-q1-q2-q4.md) (`CON-02`). Although `QR-05` establishes an upper bound of 20 library requests per rolling 60-second window across scheduled polls, retries, and confirmations, the configuration accepts any stricter rate specified by library staff (defaulting to `15` requests per rolling minute). Furthermore, opening windows must be declared as ordered, non-overlapping offset-aware intervals reflecting published building hours, finals schedules, and holiday closures. [Library building hours](https://library.utdallas.edu/about-the-library/contacts-hours-location/)

Reconciliation against `libcal.utdallas.edu` (`GET /allspaces`) on December 9, 2026 identified **16 published rooms** across three public catalogue partitions:

- **Group Study Rooms (`lid=3972`, `gid=6673` — 9 active rooms):** `25197` Bluebonnet (MC 3.618, capacity 6), `25203` Longhorn (MC 3.444, capacity 4), `25204` Mockingbird (MC 3.620, capacity 6), `25207` Prickly Pear (MC 2.520, capacity 4), `25212` Topaz (MC 3.236, capacity 4), `29701` Alamo (MC 3.442, capacity 4), `135764` Pinto (MC 3.614, capacity 2), `135766` Mesquite (MC 3.708, capacity 8), and `150306` Honeybee (MC 3.710, capacity 8).
- **Smart Rooms (`lid=4255`, `gid=7112` — 6 active rooms):** `25196` Smart Austin Room (MC 3.232, capacity 10), `25198` Smart Chili Room (MC 3.701, capacity 4), `25206` Smart Pecan Room (MC 2.514, capacity 10), `25209` Smart Rio Grande Room (MC 3.706, capacity 10), `26722` Smart Jalapeño Room (MC 3.602, capacity 6), and `26723` Smart Armadillo Room (MC 2.512, capacity 10).
- **Mindfulness (`lid=16674`, `gid=35207` — 1 active room):** `140582` Mindfulness (MC 2.518, capacity 2). *(Operators restricting polling strictly to the 15 P1 Group Study and Smart Room spaces may omit this third source entry.)*

Notably, whereas the public landing index enumerates 9 Group Study Rooms, 8 Smart Rooms, and 1 One Button Studio, the raw availability endpoint (`POST /spaces/availability/grid`) continues to emit slot records for three unpublished room identifiers whose `/space/<eid>` pages report `"This resource is temporarily unavailable."`: `25205` (Monarch) under Group Study Rooms, alongside `25199` (Purple Sage — One Button Studio, excluded by P1 scope) and `25211` (Smart Tejas Room) under Smart Rooms. Furthermore, library staff periodically toggle individual spaces between published and temporarily unavailable states during operating hours (as observed when `25207` Prickly Pear transitioned back online on December 9, 2026). Consequently, the configuration lists known offline identifiers in `ignored_room_ids`, sets `allow_known_room_toggles` to `true`, and retains `ignore_unlisted_grid_rooms` as `false`; therefore, transitions within the declared `room_ids ∪ ignored_room_ids` inventory update room activation cleanly in SQLite (`rooms.active`), whereas an empty catalogue, malformed slot record, or unexpected room identifier outside that known scope still fails closed. [LibCal index](https://libcal.utdallas.edu/) · [All rooms](https://libcal.utdallas.edu/allspaces) · [Group calendar](https://libcal.utdallas.edu/spaces?gid=6673&lid=3972) · [Smart calendar](https://libcal.utdallas.edu/spaces?gid=7112&lid=4255) · [Mindfulness calendar](https://libcal.utdallas.edu/spaces?lid=16674&gid=35207)

To configure a local worker run, copy `availability-config.example.json` to the untracked `availability-config.json` path and adjust `approval_reference`, `requests_per_minute`, and `open_windows`:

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

### Supported Source Formats and Budget Controls

- **`json-feed`:** Issues credential-free `HTTPS GET` requests to an approved JSON endpoint returning `{"slots": [...]}` with integer `itemId`, offset-aware ISO-8601 `start` and `end`, and optional `className` (where a non-empty `className` denotes an unavailable interval).
- **`libcal-grid`:** Issues read-only `POST /spaces/availability/grid` form requests accompanied by a validated same-host `Referer` header (`CON-02`). Each partition validates its returned room catalogue against `room_ids` and bounds queried dates to the active seven-day watch horizon (`FR-01`). Setting `grid_naive_local` to `true` attaches the `America/Chicago` offset to wall-clock grid timestamps. Moreover, `LiveAvailabilityReader` caches validated room catalogues for 15 minutes (`900` s) to halve steady-state HTTP traffic, invalidating the cache immediately upon any `ScraperError` or `ValidationError`.

All outbound HTTP operations traverse a single `RollingRateLimiter` (`ADR-02`, `QR-05`), reject HTTP `3xx` redirects, and persist upstream `HTTP 429` `Retry-After` cooldown deadlines to disk so that restarts honor remaining backoff intervals without delay drift. In addition, reaching the end of an opening window halts both scheduled reads and pending confirmations immediately.

## Execution and Health Monitoring

Run these commands from the repository root after completing the [environment setup](../README.md#one-time-environment-setup).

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

First, `--check` validates schema, URL policy, room-list disjointness, and request-budget bounds without initiating network traffic. Second, `--once` executes a single read, match, and confirmation cycle within an active opening window. Third, omitting `--once` runs continuous paced polling against the shared `SRS_DATABASE`. Operators can inspect the resulting `ReadCycle` status—including the last complete read timestamp, active room inventory, upcoming free slot count, rolling one-hour read failures, and confirmation failures—at `/operator/health` without exposing student personal data (`UC-04`, `FR-14`, `QR-06`, `ADR-04`). Always isolate `fixture-cycle` runs in a separate database file (for example, `SRS_DATABASE=src/instance/fixture.sqlite`) so synthetic claims cannot suppress live watch notifications.

## Controlled Verification Evidence

1. **Loopback HTTPS Endurance Check (`FR-03`, `FR-05`, `FR-14`, `QR-05`):** Across a simulated one-hour run against a local HTTPS server modeling 17 rooms over two partitions, the worker issued 167 requests at a 90-second cadence, peaked at 6 requests per rolling minute, preserved the prior snapshot across an injected `HTTP 429` throttle, suppressed a slot withdrawn prior to confirmation, and recorded 17 unique alert claims.
2. **Recorded Public Calendar Replay (`FR-04`, `FR-12`):** All 1,808 dated intervals captured from the public calendars on December 9, 2026 (`704` Group Study intervals across 8 rooms and `1,104` Smart Room intervals across 6 rooms) parsed cleanly through `study_room_libcal` and imported via the Flask CLI, yielding 9 confirmed claims for an active test watch on the initial cycle and 0 duplicate claims on the subsequent cycle.
3. **Remaining Institutional Gates:** Live student authentication (`CON-01`, `Q3`), external email-provider acceptance timing (`QR-01`), and sustained recurring campus polling terms (`Q1`, `Q2`, `Q4`) remain governed by the checks in the [verification guide](verification.md). [Study room reservation rules](https://library.utdallas.edu/about-the-library/reserve-a-study-room/)
