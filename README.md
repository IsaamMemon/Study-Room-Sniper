# Study Room Sniper

Study Room Sniper helps UT Dallas students find an open study room at Eugene McDermott Library. A student can save a date, time window and minimum group size (UC-01, FR-01). When the reader confirms a matching opening, the app groups the matches into one alert with LibCal booking links (UC-02, FR-04 through FR-07). Students complete reservations on LibCal (CON-02).

The Flask app and the availability worker share one SQLite database (ADR-01). The worker reads the public LibCal calendar for the live demo. Students use demo sign-in, and the app simulates email alerts. Campus NetID sign-in and real email delivery are deferred.

See the [P1 requirements proposal (PDF)](docs/Study_Room_Sniper_P1.pdf) and the [P2 analysis and design report (PDF)](docs/Study_Room_Sniper_P2.pdf) for the baseline specifications.

## One-time environment setup

From the repository root, create a virtual environment with Python 3.11 or later and install the dependencies.

**Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```

**macOS / Linux:**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Calling the virtual environment's interpreter directly avoids PowerShell activation restrictions. `run.py` and the app tests can also use a local `.venv` or `venv` built with the same Python major and minor version as the system interpreter.

## Run the fixture demo

Run the web app and the fixture reader against the same demo database. Use a fresh filename for each walkthrough so prior watches and alert claims stay out of the run.

```powershell
# Windows (PowerShell)
$env:SRS_DATABASE = "src/instance/fixture-demo.sqlite"
.\.venv\Scripts\python -m flask --app run.py run
```

```sh
# macOS / Linux
export SRS_DATABASE=src/instance/fixture-demo.sqlite
.venv/bin/python -m flask --app run.py run
```

In a second terminal at the repository root, load the sample slots into that demo database.

```powershell
# Windows (PowerShell)
$env:SRS_DATABASE = "src/instance/fixture-demo.sqlite"
.\.venv\Scripts\python -m flask --app run.py fixture-cycle
```

```sh
# macOS / Linux
SRS_DATABASE=src/instance/fixture-demo.sqlite .venv/bin/python -m flask --app run.py fixture-cycle
```

1. Open `http://127.0.0.1:5000` and sign in with a demo NetID such as `student-demo` and an address such as `student@example.test`.
2. Open **Room availability** and look for the **Fixture** badge. Create a watch for tomorrow from 2 to 3 p.m. Central with a group size of 6. Select **Check matching slots**, then **Save watch**.
3. Run `fixture-cycle` again. The terminal shows one simulated alert for the watch. Refresh **My watches** to see the match. Run the same command again and check that `watch_slot_items_claimed` is 0.
4. Cancel the watch. Sign out, then choose **Enter operator demo** to see the snapshot time and read counts.

The web app and worker use `SRS_DATABASE` first, then `STUDY_ROOM_SNIPER_DB`. With neither set, they use `src/instance/study-room-sniper.sqlite`.

For a live demo, configure a separate SQLite database and use the same `SRS_DATABASE` value for the web app and worker. The worker targets a live read every 30 seconds during the configured library hours. When the calendar tab is visible, it checks for updates every four seconds. [Worker setup and live test results](docs/availability-worker.md)

## Verification checks

After completing **One-time environment setup** above, run the application, persistence and worker tests from the repository root:

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -B -m unittest discover -s tests -t .
```

```sh
# macOS / Linux
.venv/bin/python -B -m unittest discover -s tests -t .
```

The standalone LibCal parser and offline replay suite in [`spikes/S-01`](spikes/S-01/README.md) uses only the Python 3.11 standard library and runs without third-party packages:

```sh
python -B -S -m unittest discover -s spikes/S-01/tests -t spikes/S-01
```

## Reproducing the P2 polling replay

Run the 24-hour P2 scheduling replay (17 rooms, 200 Active watches, at most 20 requests per rolling minute under QR-05, and at most 120 s between reads of any room under FR-03):

```sh
python docs/spikes/availability/replay.py
```

With a simulated delivery delay of 5 seconds, 100 of 100 persistent openings meet the 180-second QR-01 target. With a 90-second delay, 87 of 100 meet it. [Availability spike notes](docs/spikes/availability/README.md) · [Recorded results](docs/spikes/availability/result.json)

## Specification and design index

- **Requirements baseline:** [requirements](docs/requirements.md), [constraints](docs/constraints.md) and [verification guide](docs/verification.md).
- **Analysis and architecture:** [use-case analysis](docs/analysis.md), [architecture](docs/architecture.md), [design rationale](docs/decisions.md) and [traceability](docs/traceability.md).
- **Project records:** [revision log](docs/records.md), [elicitation notes](docs/elicitation/README.md) and [plan to P3](docs/plan.md).

## Course and workflow

CE/CS/SE 3354 Software Engineering, Fall 2026 · Team 4, Section 003 · Prof. Sekir.

Alexander Eng, Arshan Khimani, Lee Baillard, Mayand Dhami, Henry McGahan and Isaam Memon.

Work on a `type/description` branch, start each commit message with its GitHub issue number, and have an independent teammate review the pull request before merging to `main`. Any change to a baselined P1 requirement goes through a `change-request` issue under the [working agreement](docs/plan.md).
