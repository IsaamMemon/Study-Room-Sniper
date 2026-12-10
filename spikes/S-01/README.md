# Spike S-01 · LibCal availability reader and offline replay

Covers A1, A2, A6, FR-03, FR-04, FR-05, FR-14, QR-05, CON-02, ADR-02, Q1 and Q2.

This directory holds saved public-page fixtures, a standard-library replay CLI, and unit tests for the shared reader in [`src/study_room_libcal`](../../src/study_room_libcal) (C3). The parser reads embedded `resources.push({...})` room metadata from `<script>` tags with a static lexer (never executing page scripts), validates `{slots: [...]}` JSON responses, and reports observed `unavailable -> available` changes between consecutive snapshots. Transport errors, redirects, rate-limit deferrals and malformed payloads fail closed while keeping the prior complete snapshot and its `checked_at` timestamp untouched (UC-02 turn 1a, FR-14). Integration with SQLite (S1) and watch matching (C4) is covered in the [availability worker guide](../../docs/availability-worker.md).

## Offline checks and replay

Run these checks from the repository root with Python 3.11 or later. Every command runs offline using only the Python standard library:

```sh
# Full S-01 unit-test suite (-B skips __pycache__ files)
python -B -m unittest discover -s spikes/S-01/tests -t spikes/S-01 -v

# Pure standard-library run without site-packages or third-party tzdata
python -B -S -m unittest discover -s spikes/S-01/tests -t spikes/S-01 -v

# Default two-cycle fixture replay (text summary)
python -B spikes/S-01/cli.py

# Export the final snapshot in the watch-service cycle import format
python -B -S spikes/S-01/cli.py --format prototype
```

The default run replays three sample rooms across two slot snapshots and reports one observed opening along with PII-free `ReadHealth` counters (FR-14, QR-06). Pass `--format json` for the full JSON report, or `--html` and `--slots` to replay custom saved captures in order.

## Saved fixtures

The files under `fixtures/` exercise public McDermott Library LibCal formats across three rooms and six intervals over two cycles:

| File | Purpose |
| --- | --- |
| `fixtures/public_rooms_page.html` | Public LibCal-shaped HTML with two Group Study Rooms (`lid=3972, gid=6673`, `eid` `24501` and `24502`) and one Smart Room (`lid=4255, gid=7102`, `eid` `26810`), covering escaped titles (`\"`, `\/`, `\u2014`), nested JS literals and inert HTML comments or non-script tags. |
| `fixtures/slots_cycle_1.json` | Baseline snapshot with five offset-aware (`-06:00`) intervals across the three rooms. |
| `fixtures/slots_cycle_2.json` | Second snapshot covering all six transition cases: `unavailable -> available` (room `24501`, `10:00–10:30-06:00`, emits one opening), `available -> available`, `unavailable -> unavailable`, `unavailable -> missing`, `missing -> available` and `available -> unavailable`. |
| `fixtures/malformed_slots.json` | Negative fixture with an unknown `itemId`, offsetless timestamps, an inverted range (`end <= start`) and a non-string `className` to check fail-closed validation. |

## Cycle import format

`AvailabilitySnapshot.to_prototype_payload()` and `cli.py --format prototype` emit the JSON structure read by Flask's `fixture-cycle` command (C3 to C4):

```json
{
  "rooms": [
    {
      "source_room_id": "24501",
      "name": "MC 2.404 — \"Quiet\" Group Study (Floor 2/North)",
      "capacity": 6,
      "active": true
    }
  ],
  "slots": [
    {
      "room_id": "24501",
      "slot_start": "2026-11-10T10:00:00-06:00",
      "slot_end": "2026-11-10T10:30:00-06:00",
      "is_free": true
    }
  ]
}
```
