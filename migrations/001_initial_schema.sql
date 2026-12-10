PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    netid TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_room_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    target_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    min_group_size INTEGER NOT NULL CHECK (min_group_size > 0),
    email_enabled INTEGER NOT NULL DEFAULT 1 CHECK (email_enabled IN (0, 1)),
    push_enabled INTEGER NOT NULL DEFAULT 0 CHECK (push_enabled IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('active', 'cancelled', 'expired')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    cancelled_at TEXT,
    expired_at TEXT,
    CHECK (end_time > start_time)
);

CREATE INDEX IF NOT EXISTS idx_watches_student_status
    ON watches(student_id, status);

CREATE TABLE IF NOT EXISTS read_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    rooms_expected INTEGER NOT NULL CHECK (rooms_expected >= 0),
    rooms_read INTEGER NOT NULL DEFAULT 0 CHECK (rooms_read >= 0),
    error_code TEXT
);

CREATE INDEX IF NOT EXISTS idx_read_cycles_status_completed
    ON read_cycles(status, completed_at);

CREATE INDEX IF NOT EXISTS idx_read_cycles_legacy_stamp
    ON read_cycles(status, completed_at)
    WHERE completed_at NOT GLOB '????-??-??T??:??:??.??????Z' OR completed_at IS NULL;

CREATE TABLE IF NOT EXISTS live_read_cycles (
    read_cycle_id INTEGER PRIMARY KEY REFERENCES read_cycles(id) ON DELETE CASCADE,
    confirmation_failures INTEGER NOT NULL DEFAULT 0 CHECK (confirmation_failures >= 0),
    confirmation_error_code TEXT
);

CREATE TABLE IF NOT EXISTS availability_content (
    read_cycle_id INTEGER PRIMARY KEY REFERENCES read_cycles(id) ON DELETE CASCADE,
    version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS availability_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    read_cycle_id INTEGER NOT NULL REFERENCES read_cycles(id) ON DELETE CASCADE,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    slot_start TEXT NOT NULL,
    slot_end TEXT NOT NULL,
    is_free INTEGER NOT NULL CHECK (is_free IN (0, 1)),
    CHECK (slot_end > slot_start),
    UNIQUE (read_cycle_id, room_id, slot_start, slot_end)
);

CREATE INDEX IF NOT EXISTS idx_availability_slots_room_time
    ON availability_slots(room_id, slot_start, slot_end);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES students(id),
    read_cycle_id INTEGER NOT NULL REFERENCES read_cycles(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (student_id, read_cycle_id)
);

CREATE TABLE IF NOT EXISTS alert_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES alerts(id),
    watch_id INTEGER NOT NULL REFERENCES watches(id),
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    slot_start TEXT NOT NULL,
    slot_end TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'claimed', 'suppressed')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (slot_end > slot_start),
    UNIQUE (watch_id, room_id, slot_start, slot_end)
);

CREATE INDEX IF NOT EXISTS idx_alert_items_alert_state
    ON alert_items(alert_id, state);

CREATE TABLE IF NOT EXISTS delivery_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES alerts(id),
    channel TEXT NOT NULL CHECK (channel IN ('email', 'push')),
    attempt_number INTEGER NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'unknown')),
    attempted_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    finished_at TEXT,
    provider_receipt TEXT,
    UNIQUE (alert_id, channel, attempt_number)
);
