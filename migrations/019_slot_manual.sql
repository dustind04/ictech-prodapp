-- =============================================================
-- 019 — manual edits stick
-- =============================================================
-- Fields changed by hand on Admin → Slots are recorded here as JSON
-- {field: value}. Every automatic import (Drive Input List, Planning
-- Center sync, the Import page) re-applies them afterwards, so a hand
-- edit wins until the weekly clear (or "Release hand edits").
ALTER TABLE slot ADD COLUMN manual TEXT;
