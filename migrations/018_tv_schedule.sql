-- =============================================================
-- 018 — TV power schedule (Admin → TV power)
-- =============================================================
-- On/off times per weekday for the TV on the Pi's HDMI, sent over
-- HDMI-CEC by tv_cec.py. weekday: Monday=0 … Sunday=6 (Python's
-- datetime.weekday()); at: 'HH:MM' church time.
CREATE TABLE IF NOT EXISTS tv_schedule (
    id       INTEGER PRIMARY KEY,
    weekday  INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    at       TEXT NOT NULL CHECK (at GLOB '[0-2][0-9]:[0-5][0-9]'),
    action   TEXT NOT NULL CHECK (action IN ('on', 'off')),
    enabled  INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    UNIQUE (weekday, at, action)
);
