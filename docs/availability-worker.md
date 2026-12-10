# Availability worker

The Flask `availability-worker` command polls LibCal during the configured library hours (ADR-01, ADR-02, FR-03). A lock beside the shared SQLite database limits each database to one worker. The worker matches Active watches in Central time and checks matching slots again before claiming them (FR-04, FR-05). SQLite records one claim per watch, room and slot (FR-12, ADR-03).

When a source fails, the worker keeps the last complete snapshot and its original timestamp (UC-02 turn 1a, FR-14). A slot qualifies only if it passes confirmation and still has a future start time when the worker claims it (UC-02 turn 3a). The worker writes JSON cycle summaries to standard output. Use `--show-emails` to see simulated emails on standard error.

## Source configuration and inventory

Before running live reads, record the endpoints, room IDs, date horizon, hours and request rate approved by McDermott Library (CON-02). Follow the library's limit within the project's ceiling of 20 requests per rolling minute, including polls, retries and confirmations (QR-05). The budget must fit a complete read. The configuration check reserves three requests per grid source and two per JSON feed for that read. Enter dated, non-overlapping opening intervals with explicit UTC offsets, including finals and holiday changes. [Library questions Q1, Q2 and Q4](elicitation/library-q1-q2-q4.md) · [Library hours](https://library.utdallas.edu/about-the-library/contacts-hours-location/)

The public calendars showed 16 published spaces across three locations on 9 December 2026.

- **Group Study Rooms (`lid=3972`, `gid=6673` · 9 active rooms):** `25197` Bluebonnet (MC 3.618, 6 seats), `25203` Longhorn (MC 3.444, 4 seats), `25204` Mockingbird (MC 3.620, 6 seats), `25207` Prickly Pear (MC 2.520, 4 seats), `25212` Topaz (MC 3.236, 4 seats), `29701` Alamo (MC 3.442, 4 seats), `135764` Pinto (MC 3.614, 2 seats), `135766` Mesquite (MC 3.708, 8 seats) and `150306` Honeybee (MC 3.710, 8 seats).
- **Smart Rooms (`lid=4255`, `gid=7112` · 6 active rooms):** `25196` Smart Austin Room (MC 3.232, 10 seats), `25198` Smart Chili Room (MC 3.701, 4 seats), `25206` Smart Pecan Room (MC 2.514, 10 seats), `25209` Smart Rio Grande Room (MC 3.706, 10 seats), `26722` Smart Jalapeño Room (MC 3.602, 6 seats) and `26723` Smart Armadillo Room (MC 2.512, 10 seats).
- **Mindfulness (`lid=16674`, `gid=35207` · 1 active room):** `140582` Mindfulness (MC 2.518, 2 seats). This room is included in the local example. The P1 scope covers Group Study and Smart Rooms.

P1 calls for nine Group Study Rooms and eight Smart Rooms. The example reflects the rooms published on the observation date. The grid also returned temporarily unavailable rooms, including Monarch (`25205`) and Smart Tejas (`25211`). With `allow_known_room_toggles` enabled, the worker can restore known rooms when they return to the catalogue. Purple Sage (`25199`), the One Button Studio, stays out of the UT Dallas example's inventory even if the catalogue lists it again. The example rejects unknown IDs and keeps the last complete snapshot if a catalogue is empty or a slot is malformed. [LibCal index](https://libcal.utdallas.edu/) · [All rooms](https://libcal.utdallas.edu/allspaces) · [Group calendar](https://libcal.utdallas.edu/spaces?gid=6673&lid=3972) · [Smart calendar](https://libcal.utdallas.edu/spaces?gid=7112&lid=4255) · [Mindfulness calendar](https://libcal.utdallas.edu/spaces?lid=16674&gid=35207)

Copy `availability-config.example.json` to `availability-config.json`. Replace `REPLACE_WITH_LIBRARY_APPROVAL` and set the approved request rate and opening windows before polling. You can run `--check` with the placeholder. The example targets a new sweep every 30 seconds under a shared cap of 20 requests per rolling minute. The worker waits for enough capacity to complete a full sweep. Its dated windows follow the published library hours through the end of finals at 8 p.m. Central on December 16, 2026. Update the windows from the posted schedule before running beyond that date. The excerpt below shows one source.

```json
{
  "approval_reference": "REPLACE_WITH_LIBRARY_APPROVAL",
  "requests_per_minute": 20,
  "interval_seconds": 30,
  "open_windows": [
    {"opens": "2026-12-09T07:00:00-06:00", "closes": "2026-12-10T00:00:00-06:00"}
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
- **`libcal-grid`:** Uses the read-only `POST /spaces/availability/grid` request with a validated same-host `Referer` (CON-02). Each source validates its catalogue and reads from today through the furthest Active watch date, up to the seven-day watch limit (FR-01). With no future watch, the worker requests today. `grid_naive_local: true` interprets offsetless times in `America/Chicago`. The worker caches validated catalogues for 15 minutes and clears a source's cache when its read fails. With `allow_known_room_toggles` enabled, confirmation fetches the catalogue again. That request counts toward the shared rate limit.

All sources and confirmations share a rolling request budget (ADR-02, QR-05). The reader rejects redirects and saves `Retry-After` deadlines so backoff survives a restart. The worker checks library hours before each request. A request already in flight can finish after closing.

## Running and monitoring the worker

From the repository root, run the worker with the virtual environment from the [setup instructions](../README.md#one-time-environment-setup). Use `--check` to validate a configuration offline. Run the polling commands only for an approved source and schedule.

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

`--once` runs one read, match and confirmation cycle during a configured opening window. The continuous command polls at `interval_seconds` during those windows. The operator page at `/operator/health` shows the last snapshot time, active rooms, upcoming free slots and failures in the past hour (UC-04, FR-14). Use the separate SQLite database in the [fixture demo](../README.md#run-the-fixture-demo) when testing with sample slots.

## Verification evidence

On December 9, 2026, three live checks on a 90-second interval each read 16 McDermott rooms. One demo watch matched six room slots. The worker confirmed all six and grouped them into one simulated email. The next two cycles produced zero duplicate claims. The run used 16 requests in total and peaked at 10 in a rolling minute.

The availability page checks a small local JSON response every four seconds while visible and auto-refresh is enabled. It fetches the room list when rooms or openings change, a slot starts or the Dallas date changes. Identical snapshots update the last check time in place. Every browser uses the same worker, which makes the LibCal requests independently.

A faster verification run on December 9, 2026, completed six live sweeps at a median 30-second interval without failures. Each sweep read 16 rooms. The highest rolling count reported at cycle completion was nine requests. A test watch received one batch of three confirmed matches and the next sweep produced zero duplicates.

1. **Loopback HTTPS endurance run (FR-03, FR-05, FR-14, QR-05):** Over a simulated one-hour run against a local HTTPS server modeling 17 rooms across two partitions, the worker made 167 requests on a 90 s cadence, peaked at 6 requests per rolling minute, kept the last complete snapshot across an injected `HTTP 429` response, suppressed a slot withdrawn before confirmation, and recorded 17 unique alert claims.
2. **Captured public calendar replay (FR-04, FR-12):** All 1,808 dated intervals captured from the public calendars on 9 December 2026 (704 Group Study intervals across 8 rooms and 1,104 Smart Room intervals across 6 rooms) parsed through `study_room_libcal` and imported via the Flask CLI, producing 9 claims for an active test watch on the first cycle and 0 duplicates on the next cycle.
3. **Release checks.** The local demo uses demo sign-in and simulated email. A campus release needs approved NetID sign-in (CON-01, Q3), mail-provider timing evidence (QR-01) and written polling terms (Q1, Q2, Q4). [Verification guide](verification.md) · [Library reservation policy](https://library.utdallas.edu/about-the-library/reserve-a-study-room/)
