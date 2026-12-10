# Study Room Sniper

Study Room Sniper helps an enrolled UT Dallas student find an open study space at Eugene McDermott Library. When rooms are full, a student must otherwise refresh the public calendar repeatedly to catch a cancellation or released hold. With Study Room Sniper, the student saves a requested date, time window and minimum group size once (UC-01, FR-01). When a qualifying interval opens and passes a fresh confirmation read (UC-02, FR-04, FR-05), the service prepares one batched alert with a direct link to the library booking page (FR-06, FR-07, CON-02). The student completes any reservation on LibCal.

Following the P2 modular monolith design (ADR-01), this repository combines the Flask web interface (C1, C2, C6), the SQLite store (S1), the matcher and deduplication claims (C4, C5, ADR-03), and the rate-limited read-only availability reader (C3, ADR-02). Local runs use synthetic student sessions and console-simulated email while campus NetID sign-in (CON-01, Q3) and recurring library polling terms (CON-02, Q1, Q2) await institutional approval.

See the [P1 requirements proposal (PDF)](docs/Study_Room_Sniper_P1.pdf) and the [P2 analysis and design report (PDF)](docs/Study_Room_Sniper_P2.pdf) for the baseline specifications.

## One-time environment setup

Create a Python 3.11+ virtual environment and install `requirements.txt` (`Flask` and Windows `tzdata`) from the repository root before running the web application or the `tests/` suite:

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

Invoking the virtual environment's interpreter directly avoids PowerShell script-activation restrictions. Both `run.py` and `tests/` also attach a local `.venv` or `venv` built with the same Python major and minor version when run with the system interpreter.

## Running locally

Start the Flask web interface from the repository root:

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -m flask --app run.py run
```

```sh
# macOS / Linux
.venv/bin/python -m flask --app run.py run
```

Open `http://127.0.0.1:5000` to sign in with a local demo profile, browse current room availability (`/availability`), save up to five Active watches (UC-01, FR-13) or cancel an Active watch (UC-03, FR-09).

To exercise an offline fixture read in a second terminal, point `SRS_DATABASE` at a separate SQLite file so synthetic alerts cannot claim slots for live watches:

```powershell
# Windows (PowerShell)
$env:SRS_DATABASE = "src/instance/fixture.sqlite"
.\.venv\Scripts\python -m flask --app run.py fixture-cycle
```

```sh
# macOS / Linux
SRS_DATABASE=src/instance/fixture.sqlite .venv/bin/python -m flask --app run.py fixture-cycle
```

Start a web instance with the same `SRS_DATABASE` value to inspect fixture results in the browser. Both the web app and the worker resolve `SRS_DATABASE` first, then `STUDY_ROOM_SNIPER_DB`, and default to `src/instance/study-room-sniper.sqlite`.

See the [availability worker guide](docs/availability-worker.md) for live reads, opening windows (FR-03), the shared request budget (QR-05) and operator health (UC-04, FR-14).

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

With a 5 s delivery delay, all 100 persistent openings meet the 180 s QR-01 target; with a 90 s delivery delay, 87 of 100 finish within 180 s. Method and recorded figures are in the [availability spike notes](docs/spikes/availability/README.md) and [result.json](docs/spikes/availability/result.json).

## Specification and design index

- **Requirements baseline:** [requirements](docs/requirements.md), [constraints](docs/constraints.md) and [verification guide](docs/verification.md).
- **Analysis and architecture:** [use-case analysis](docs/analysis.md), [architecture](docs/architecture.md), [design rationale](docs/decisions.md) and [traceability](docs/traceability.md).
- **Project records:** [revision log](docs/records.md), [elicitation notes](docs/elicitation/README.md) and [plan to P3](docs/plan.md).

## Course and workflow

CE/CS/SE 3354 Software Engineering, Fall 2026 · Team 4, Section 003 · Prof. Sekir.

Alexander Eng, Arshan Khimani, Lee Baillard, Mayand Dhami, Henry McGahan and Isaam Memon.

Work on a `type/description` branch, start each commit message with its GitHub issue number, and have an independent teammate review the pull request before merging to `main`. Any change to a baselined P1 requirement goes through a `change-request` issue under the [working agreement](docs/plan.md).
