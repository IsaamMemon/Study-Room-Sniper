# Spike S-01: LibCal Availability Reader, Fixtures, and Offline Replay

**Requirements and Decisions Addressed:** `A1`, `A2`, `A6`, `FR-03`, `FR-04`, `FR-05`, `FR-14`, `QR-05`, `CON-02`, `ADR-02`, `Q1`, `Q2`.

This spike provides deterministic public-page fixtures, a zero-dependency replay CLI, and an isolated unit-test suite exercising the shared availability reader in [`src/study_room_libcal`](../../src/study_room_libcal) (`C3`). Specifically, the reader extracts embedded `resources.push({...})` room metadata from `<script>` blocks via static lexing without executing page scripts, validates `{slots: [...]}` JSON payloads, and identifies conservative `unavailable -> available` transitions across consecutive valid snapshots. Furthermore, any transport, redirect, rate-limit, or schema failure aborts the cycle fail-closed while preserving the last valid snapshot and its original `checked_at` timestamp (`UC-02` Alternate Turn 1a, `FR-14`). Production integration with the watch store (`S1`) and matching workflow (`C4`) is documented in the [availability worker guide](../../docs/availability-worker.md).

## Offline Verification and Replay Commands

Execute the following deterministic checks from the repository root using Python 3.11 or later. All commands operate strictly offline using the Python standard library alone:

```bash
# Run the complete S-01 unit-test suite (-B suppresses __pycache__ generation)
python -B -m unittest discover -s spikes/S-01/tests -t spikes/S-01 -v

# Verify pure standard-library execution without site-packages or external tzdata
python -B -S -m unittest discover -s spikes/S-01/tests -t spikes/S-01 -v

# Replay the default two-cycle fixture set (human-readable summary)
python -B spikes/S-01/cli.py

# Export the final cycle snapshot in watch-service cycle import format
python -B -S spikes/S-01/cli.py --format prototype
```

By default, the CLI replays three representative rooms across two consecutive slot cycles and reports one observed opening alongside PII-free `ReadHealth` counters (`FR-14`, `QR-06`). Supplying `--format json` outputs the complete structured report, whereas `--html` and `--slots` allow replaying custom saved captures in chronological order.

## Representative Fixture Inventory (`fixtures/`)

The saved fixtures model public McDermott Library LibCal responses across three rooms and six distinct time intervals over two cycles:

| File | Verification Purpose |
| --- | --- |
| `fixtures/public_rooms_page.html` | Public LibCal-shaped HTML containing two Group Study Rooms (`lid=3972, gid=6673`, `eid` `24501` and `24502`) and one Smart Room (`lid=4255, gid=7102`, `eid` `26810`), exercising JSON-escaped titles (`\"`, `\/`, `\u2014`), nested literals, and inert HTML comments or non-script elements to confirm zero script execution. |
| `fixtures/slots_cycle_1.json` | Baseline availability snapshot comprising five offset-aware (`-06:00`) intervals across all three rooms. |
| `fixtures/slots_cycle_2.json` | Subsequent snapshot exercising all six transition classes: `unavailable -> available` (room `24501`, `10:00–10:30-06:00`, **emits one opening**), `available -> available`, `unavailable -> unavailable`, `unavailable -> missing`, `missing -> available`, and `available -> unavailable`. |
| `fixtures/malformed_slots.json` | Negative sample containing an unknown `itemId`, offsetless timestamps, an inverted interval (`end <= start`), and a non-string `className` to verify fail-closed rejection. |

## Watch-Service Cycle Import Schema

Calling `AvailabilitySnapshot.to_prototype_payload()` or running `cli.py --format prototype` serializes the normalized room inventory and slot observations into the JSON contract consumed by Flask's `fixture-cycle` importer (`C3 -> C4`):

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
