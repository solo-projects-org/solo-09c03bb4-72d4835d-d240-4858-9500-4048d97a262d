-- Original trial table: imported once and then frozen.
-- Only the initial CSV import may write here; withdrawal/erratum flows never do.
CREATE TABLE IF NOT EXISTS segments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id      TEXT NOT NULL UNIQUE,      -- unique road segment number
    sheet_no        TEXT NOT NULL,             -- inspection sheet (one sheet -> many segments)
    p_value         REAL NOT NULL,             -- one-sided p value
    row_order       INTEGER NOT NULL UNIQUE    -- original CSV order, used for deterministic tie breaks
);

CREATE INDEX IF NOT EXISTS idx_segments_sheet ON segments(sheet_no);

-- One erratum per withdrawn sheet. The UNIQUE(sheet_no) constraint makes repeated
-- withdrawals idempotent at the database level as well as in the service logic.
CREATE TABLE IF NOT EXISTS withdrawals (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no            TEXT NOT NULL UNIQUE,
    reason              TEXT NOT NULL,
    created_at          TEXT NOT NULL,         -- ISO-8601 UTC timestamp
    total_tests         INTEGER NOT NULL,      -- original number of tests, stays fixed
    missing_count       INTEGER NOT NULL,      -- missing measurements after this erratum
    affected_segments   TEXT NOT NULL,         -- JSON: segments covered by the withdrawn sheet
    withdrawn_significant TEXT NOT NULL,       -- JSON: evidence withdrawn (baseline significant)
    withdrawn_nonsignificant TEXT NOT NULL,    -- JSON: evidence withdrawn (baseline non-significant)
    changed_significant TEXT NOT NULL,         -- JSON: correction-change: retained, sig -> non-sig
    baseline_snapshot   TEXT NOT NULL,         -- JSON: full pre-entry judgments
    resulting_snapshot  TEXT NOT NULL          -- JSON: full post-entry judgments (current)
);
