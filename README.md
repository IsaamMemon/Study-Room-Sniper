# Study Room Sniper

Study Room Sniper assists enrolled UT Dallas students in locating open study spaces at the Eugene McDermott Library. When reservations fill, students must otherwise poll the public calendar repeatedly to detect cancellations or released holds. By contrast, Study Room Sniper allows a student to register a watch once with a requested date, time window, and minimum group size (`UC-01`, `FR-01`); consequently, when a qualifying interval becomes available and passes pre-dispatch confirmation (`UC-02`, `FR-04`, `FR-05`), the system issues a batched notification containing a direct link to the library booking page (`FR-06`, `FR-07`, `CON-02`).

In accordance with the modular monolith architecture established in P2 (`ADR-01`), this repository integrates the Flask web interface (`C1`, `C2`, `C6`), the transactional SQLite persistence store (`S1`), the matching and deduplication engine (`C4`, `C5`, `ADR-03`), and the rate-limited read-only availability reader (`C3`, `ADR-02`). Local development uses synthetic student principals and console-simulated email dispatch while campus single sign-on (`CON-01`, `Q3`) and recurring library polling terms (`CON-02`, `Q1`, `Q2`) remain governed by institutional approval.

For the formal baseline specifications, consult the [P1 requirements proposal (PDF)](docs/Study_Room_Sniper_P1.pdf) and the [P2 analysis and design report (PDF)](docs/Study_Room_Sniper_P2.pdf).

## One-Time Environment Setup

Before running the web application or the application integration tests (`tests/`), create a Python 3.11+ virtual environment and install `requirements.txt` (`Flask` and Windows `tzdata`) from the repository root:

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

*(Calling `.\.venv\Scripts\python` or `.venv/bin/python` directly avoids PowerShell script-activation restrictions; moreover, `run.py` and `tests/` automatically attach a local `.venv` when invoked with a matching system Python interpreter.)*

## Running the Application Locally

Start the Flask web interface from the repository root:

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -m flask --app run.py run
```

```sh
# macOS / Linux
.venv/bin/python -m flask --app run.py run
```

Navigate to `http://127.0.0.1:5000` to authenticate a local session, inspect current room availability (`/availability`), create up to five concurrent watches (`UC-01`, `FR-13`), or cancel an active watch (`UC-03`, `FR-09`). Furthermore, in a second terminal, execute an offline fixture read cycle against the shared SQLite store (`S1`):

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -m flask --app run.py fixture-cycle
```

```sh
# macOS / Linux
.venv/bin/python -m flask --app run.py fixture-cycle
```

By default, both the web process and the background reader resolve the database path from `SRS_DATABASE` when defined, falling back to `src/instance/study-room-sniper.sqlite`. Detailed procedures for configuring approved live reads, enforcing library opening windows (`FR-03`), sharing the rolling-minute request budget (`QR-05`), and inspecting operator read health (`UC-04`, `FR-14`) appear in the [availability worker guide](docs/availability-worker.md).

## Verification Suites

After completing **One-Time Environment Setup** above (`pip install -r requirements.txt`), execute the application, persistence, and worker integration checks from the repository root:

```powershell
# Windows (PowerShell) — works via .\.venv\Scripts\python or plain python once .venv is installed
.\.venv\Scripts\python -B -m unittest discover -s tests -t .
```

```sh
# macOS / Linux
.venv/bin/python -B -m unittest discover -s tests -t .
```

Additionally, the standalone reader and fixture replay checks under [`spikes/S-01`](spikes/S-01/README.md) run solely against the Python 3.11 standard library without third-party dependencies (no virtual environment required):

```sh
python -B -S -m unittest discover -s spikes/S-01/tests -t spikes/S-01
```

## Reproducing the P2 Polling Simulation

To reproduce the 24-hour scheduling simulation from P2 (`17` rooms, `200` active watches, `<= 20` requests per rolling minute under `QR-05`, and `<= 120` s per-room read intervals under `FR-03`), run:

```sh
python docs/spikes/availability/replay.py
```

Under a five-second delivery delay, all 100 persistent openings satisfy the 180-second `QR-01` latency threshold; conversely, under a 90-second delivery delay, 87 of 100 meet the deadline. Supporting methodology and reference measurements are recorded in the [availability experiment notes](docs/spikes/availability/README.md) and [result.json](docs/spikes/availability/result.json).

## Specification and Design Index

- **Requirements Baseline:** [functional and quality requirements](docs/requirements.md), [design constraints](docs/constraints.md), and [verification procedures](docs/verification.md).
- **Analysis and Architecture:** [use cases and sequence models](docs/analysis.md), [component and deployment views](docs/architecture.md), [architectural decision records](docs/decisions.md), and [requirements traceability](docs/traceability.md).
- **Project Governance:** [revision log](docs/records.md), [stakeholder elicitation artifacts](docs/elicitation/README.md), and [P3 schedule and risk register](docs/plan.md).

## Course Context and Workflow

CE/CS/SE 3354 Software Engineering, Fall 2026 · Team 4, Section 003 · Prof. Sekir.

Alexander Eng, Arshan Khimani, Lee Baillard, Mayand Dhami, Henry McGahan, and Isaam Memon.

Create a `type/description` feature branch for each task, prefix every commit message with its corresponding GitHub issue identifier, and obtain an independent teammate pull-request review prior to merging into `main`. Any proposed modification to a baselined P1 requirement must be submitted through a `change-request` issue in accordance with the [team working agreement](docs/plan.md).
