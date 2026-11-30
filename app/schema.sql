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

-- Query index for per-sheet judgments (see app/holm_index.py).  Populated at
-- import time, upgraded in place for existing databases, and updated inside
-- the withdrawal transaction.  Sheet queries read only these tables plus the
-- sheet's own segment rows; ranks cost O(log N) index records each.

-- Static global order of segments by (p_value, row_order): equal p values keep
-- the original table row order.  Written once, never updated afterwards.
CREATE TABLE IF NOT EXISTS holm_positions (
    segment_id      TEXT PRIMARY KEY,        -- references segments.segment_id
    pos             INTEGER NOT NULL UNIQUE  -- 1-based position in the global order
);

-- Fenwick tree over positions: cnt at idx covers the lowbit(idx) positions
-- ending at idx.  A position counts 1 while its evidence participates.
-- Holm rank = prefix sum, read with O(log N) rows.
CREATE TABLE IF NOT EXISTS holm_bit (
    idx             INTEGER PRIMARY KEY,     -- 1..N Fenwick index
    cnt             INTEGER NOT NULL
);

-- Lazy segment tree over positions for the Holm step-down cut.  Leaf value is
-- R_i - rank_i (R_i = highest rank whose threshold the p value fails); a
-- participating position fails iff its value >= 0.  maxv is NULL for ranges
-- with no participating leaves; lazy holds increments not yet pushed down.
CREATE TABLE IF NOT EXISTS holm_seg (
    node            INTEGER PRIMARY KEY,     -- 1 = root, children 2n / 2n+1
    lo              INTEGER NOT NULL,
    hi              INTEGER NOT NULL,
    cnt             INTEGER NOT NULL,        -- participating leaves in range
    maxv            INTEGER,                 -- max leaf value in range (NULL if none)
    lazy            INTEGER NOT NULL DEFAULT 0
);

-- Index metadata: m (original number of tests, fixed) and alpha.
CREATE TABLE IF NOT EXISTS holm_meta (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);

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
