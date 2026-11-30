"""Tests for the per-sheet current-judgment query path (query index)."""

import io
import json
import math
import random
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app import services  # noqa: E402
from app import holm_index  # noqa: E402
from app.db import get_db, read_snapshot  # noqa: E402
from app.holm import DEFAULT_ALPHA  # noqa: E402


def _sheet_payload(client, sheet_no):
    resp = client.get(f"/api/sheets/{sheet_no}/judgment")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["ok"] is True
    return payload


def _state_by_id(client):
    state = client.get("/api/state").get_json()
    return {s["segment_id"]: s for s in state["segments"]}, state


def _assert_sheet_matches_state(client, sheet_no):
    """Sheet-query result must equal the full-table judgment restricted to the sheet."""
    payload = _sheet_payload(client, sheet_no)
    by_id, state = _state_by_id(client)
    expected = [s for s in state["segments"] if s["sheet_no"] == sheet_no]
    assert [s["segment_id"] for s in payload["segments"]] == [
        s["segment_id"] for s in expected
    ]
    for got in payload["segments"]:
        want = by_id[got["segment_id"]]
        for key in ("state", "rank", "threshold", "p_value", "row_order"):
            assert got[key] == want[key], (sheet_no, got["segment_id"], key)
    assert payload["total_tests"] == state["total_tests"]
    assert payload["available_count"] == state["available_count"]
    assert payload["missing_count"] == state["missing_count"]
    # Step-down cut agrees with the full-table states.
    nonsig_ranks = [
        s["rank"] for s in state["segments"]
        if s["rank"] is not None and s["state"] == "non_significant"
    ]
    assert payload["first_failure_rank"] == (
        min(nonsig_ranks) if nonsig_ranks else None
    )
    return payload


# ---------------------------------------------------------------------------
# Correctness against the full-table judgment, before/after withdrawals
# ---------------------------------------------------------------------------

def test_sheet_query_matches_full_table_through_withdrawals(imported_client):
    sheets = ["S1", "S2", "S3", "S4"]
    for sheet in sheets:
        _assert_sheet_matches_state(imported_client, sheet)

    imported_client.post("/api/withdraw", json={"sheet_no": "S1", "reason": "r1"})
    for sheet in sheets:
        _assert_sheet_matches_state(imported_client, sheet)
    # Spot-check the known correction change: R004 drops to rank 1, non-significant.
    payload = _sheet_payload(imported_client, "S2")
    assert [(s["segment_id"], s["state"], s["rank"]) for s in payload["segments"]] == [
        ("R004", "non_significant", 1),
        ("R005", "non_significant", 2),
    ]

    imported_client.post("/api/withdraw", json={"sheet_no": "S3", "reason": "r3"})
    for sheet in sheets:
        _assert_sheet_matches_state(imported_client, sheet)


def test_sheet_query_missing_segments_stay_missing(imported_client):
    imported_client.post("/api/withdraw", json={"sheet_no": "S1", "reason": "r"})
    payload = _sheet_payload(imported_client, "S1")
    for seg in payload["segments"]:
        assert seg["state"] == "missing"
        assert seg["rank"] is None
        assert seg["threshold"] is None
    assert payload["missing_count"] == 3
    assert payload["total_tests"] == 8


def test_sheet_query_unknown_sheet(imported_client):
    resp = imported_client.get("/api/sheets/NOPE/judgment")
    assert resp.status_code == 404
    assert "不存在" in resp.get_json()["error"]

    # HTML route: flash + redirect instead of JSON.
    resp = imported_client.get("/sheets/NOPE/judgment", follow_redirects=True)
    assert resp.status_code == 200
    assert "不存在" in resp.get_data(as_text=True)


def test_sheet_query_not_imported(client):
    resp = client.get("/api/sheets/S1/judgment")
    assert resp.status_code == 404
    assert "尚未导入" in resp.get_json()["error"]


def test_sheet_query_html_page(imported_client):
    resp = imported_client.get("/sheets/S2/judgment")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "检验单 S2 的现行判定" in text
    assert "R004" in text and "R005" in text
    assert "显著" in text

    # Index page exposes the lookup form.
    index = imported_client.get("/").get_data(as_text=True)
    assert "按检验单号查现行判定" in index

    # After withdrawal the page shows missing and links the erratum.
    imported_client.post("/api/withdraw", json={"sheet_no": "S2", "reason": "页面测试"})
    text = imported_client.get("/sheets/S2/judgment").get_data(as_text=True)
    assert "缺测" in text
    assert "查看本单勘误" in text


def test_sheet_query_ties_keep_original_row_order(app, client):
    csv_data = (
        "segment_id,sheet_no,p_value\n"
        "A,S1,0.01\nB,S2,0.01\nC,S2,0.01\nD,S1,0.9\n"
    )
    client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(csv_data.encode()), "t.csv")},
        content_type="multipart/form-data",
    )
    payload = _sheet_payload(client, "S2")
    # Equal p values: ranks follow the original row order (B before C).
    assert [(s["segment_id"], s["rank"]) for s in payload["segments"]] == [
        ("B", 2),
        ("C", 3),
    ]


# ---------------------------------------------------------------------------
# Index read volume: logarithmic in the total number of segments
# ---------------------------------------------------------------------------

def test_rank_index_reads_grow_logarithmically(tmp_path):
    from app import create_app

    reads = []
    for n in (256, 4096):
        app = create_app({"TESTING": True, "DB_PATH": str(tmp_path / f"n{n}.db")})
        client = app.test_client()
        csv_data = "segment_id,sheet_no,p_value\n" + "\n".join(
            f"SEG{i:05d},SH{i // 4:05d},{0.001 + (i * 7919 % 1000) / 100000.0:.5f}"
            for i in range(n)
        ) + "\n"
        resp = client.post(
            "/api/import",
            data={"csv_file": (io.BytesIO(csv_data.encode()), "big.csv")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 201

        payload = _sheet_payload(client, "SH00001")
        k = len(payload["segments"])
        stats = payload["index_reads"]
        log = math.log2(n) + 1
        # Per-segment rank costs two Fenwick prefix sums; plus two more sums
        # (available total, cut rank).  Each sum reads <= log2(N)+1 rows.
        assert stats["bit_rows"] <= (2 * k + 2) * log
        assert stats["seg_rows"] <= 2 * log
        # The query touched only this sheet's segment rows, not the table.
        assert stats["sheet_rows"] == k
        reads.append(stats["bit_rows"] + stats["seg_rows"])
    # 16x more segments -> index reads grow by less than half (log ratio 13/9).
    assert reads[1] <= reads[0] * 1.5


# ---------------------------------------------------------------------------
# Withdrawal updates the index without row-by-row rewrites
# ---------------------------------------------------------------------------

def test_withdrawal_index_update_writes_only_log_nodes(app):
    n = 5000
    with app.app_context():
        conn = get_db()
        rows = [
            {
                "segment_id": f"X{i:05d}",
                "sheet_no": f"W{i // 5:05d}",
                "p_value": 0.001 + (i * 104729 % 1000) / 100000.0,
                "row_order": i,
            }
            for i in range(n)
        ]
        services.import_segments(conn, rows)

        before = conn.total_changes
        positions = holm_index.positions_for(conn, ["X00000", "X00001"])
        holm_index.apply_withdrawal(conn, positions.values())
        written = conn.total_changes - before
        conn.rollback()

        log = math.log2(n) + 1
        # Two withdrawn segments -> O(log N) node writes, nowhere near N.
        assert written <= 2 * 8 * log
        # The frozen table and the static position map were not rewritten.
        assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == n
        assert conn.execute("SELECT COUNT(*) FROM holm_positions").fetchone()[0] == n


# ---------------------------------------------------------------------------
# Snapshot isolation: one query reads one committed state
# ---------------------------------------------------------------------------

def test_sheet_query_reads_one_committed_snapshot(app, imported_client):
    db_path = app.config["DB_PATH"]
    imported_client.post("/api/withdraw", json={"sheet_no": "S4", "reason": "setup"})

    reader = sqlite3.connect(db_path)
    reader.row_factory = sqlite3.Row
    reader.execute("PRAGMA busy_timeout = 30000")

    reader.execute("BEGIN")
    first = holm_index.sheet_judgment(reader, "S1")
    assert first["available_count"] == 7  # S4 already gone, S1 present

    # Another connection commits a withdrawal of S1 meanwhile.
    with app.app_context():
        writer = get_db()
        services.withdraw_sheet(writer, "S1", "concurrent withdrawal")

    # The held snapshot still serves the pre-withdrawal committed state.
    again = holm_index.sheet_judgment(reader, "S1")
    assert [v.state for v in again["segments"]] == ["significant"] * 3
    assert again["available_count"] == 7
    reader.execute("COMMIT")

    # A fresh snapshot sees the new committed state.
    with read_snapshot(reader):
        fresh = holm_index.sheet_judgment(reader, "S1")
    assert [v.state for v in fresh["segments"]] == ["missing"] * 3
    assert fresh["available_count"] == 4
    reader.close()


# ---------------------------------------------------------------------------
# Failure atomicity: failed writes leave query results unchanged
# ---------------------------------------------------------------------------

def test_failed_index_write_keeps_sheet_query_results(imported_client, monkeypatch):
    before = _sheet_payload(imported_client, "S2")

    def boom(conn, positions):
        raise RuntimeError("simulated index write failure")

    monkeypatch.setattr(services.holm_index, "apply_withdrawal", boom)
    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "rollback test"}
    )
    assert resp.status_code == 400
    assert "沿用上次判定" in resp.get_json()["error"]

    # Sheet query and full-table state are exactly as before; no erratum landed.
    after = _sheet_payload(imported_client, "S2")
    assert after["segments"] == before["segments"]
    assert after["available_count"] == before["available_count"]
    assert imported_client.get("/api/withdrawals").get_json()["withdrawals"] == []


# ---------------------------------------------------------------------------
# Migration: databases created by the previous version upgrade in place
# ---------------------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id TEXT NOT NULL UNIQUE,
    sheet_no TEXT NOT NULL,
    p_value REAL NOT NULL,
    row_order INTEGER NOT NULL UNIQUE
);
CREATE INDEX idx_segments_sheet ON segments(sheet_no);
CREATE TABLE withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    total_tests INTEGER NOT NULL,
    missing_count INTEGER NOT NULL,
    affected_segments TEXT NOT NULL,
    withdrawn_significant TEXT NOT NULL,
    withdrawn_nonsignificant TEXT NOT NULL,
    changed_significant TEXT NOT NULL,
    baseline_snapshot TEXT NOT NULL,
    resulting_snapshot TEXT NOT NULL
);
"""

SAMPLE_ROWS = [
    ("R001", "S1", 0.001), ("R002", "S1", 0.002), ("R003", "S1", 0.004),
    ("R004", "S2", 0.007), ("R005", "S2", 0.030), ("R006", "S3", 0.090),
    ("R007", "S3", 0.300), ("R008", "S4", 0.600),
]


def _build_legacy_db(path):
    """Create a database as the previous version would have left it."""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.executemany(
        "INSERT INTO segments (segment_id, sheet_no, p_value, row_order) "
        "VALUES (?, ?, ?, ?)",
        [(sid, sheet, p, i) for i, (sid, sheet, p) in enumerate(SAMPLE_ROWS)],
    )
    conn.execute(
        "INSERT INTO withdrawals (sheet_no, reason, created_at, total_tests, "
        "missing_count, affected_segments, withdrawn_significant, "
        "withdrawn_nonsignificant, changed_significant, baseline_snapshot, "
        "resulting_snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "S1", "旧版本留下的勘误", "2026-01-01T00:00:00Z", 8, 3,
            json.dumps([{"segment_id": s, "p_value": p}
                        for s, _, p in SAMPLE_ROWS[:3]]),
            "[]", "[]", "[]", "{}", "{}",
        ),
    )
    conn.commit()
    conn.close()


def test_existing_database_upgrades_in_place(tmp_path):
    from app import create_app

    db_path = tmp_path / "legacy.db"
    _build_legacy_db(str(db_path))

    app = create_app({"TESTING": True, "DB_PATH": str(db_path)})
    client = app.test_client()

    # Full-table query, JSON API and errata re-check all still work.
    state = client.get("/api/state").get_json()
    assert state["total_tests"] == 8
    assert state["missing_count"] == 3
    erratum = client.get("/api/sheets/S1").get_json()["erratum"]
    assert erratum["reason"] == "旧版本留下的勘误"

    # The migrated index serves sheet queries identical to the full table.
    for sheet in ("S1", "S2", "S3", "S4"):
        _assert_sheet_matches_state(client, sheet)
    payload = _sheet_payload(client, "S2")
    assert [(s["segment_id"], s["state"], s["rank"]) for s in payload["segments"]] == [
        ("R004", "non_significant", 1),
        ("R005", "non_significant", 2),
    ]

    # Restarting is idempotent, and new withdrawals keep working afterwards.
    app2 = create_app({"TESTING": True, "DB_PATH": str(db_path)})
    client2 = app2.test_client()
    resp = client2.post("/api/withdraw", json={"sheet_no": "S2", "reason": "升级后撤回"})
    assert resp.status_code == 201
    for sheet in ("S1", "S2", "S3", "S4"):
        _assert_sheet_matches_state(client2, sheet)


# ---------------------------------------------------------------------------
# Randomized cross-check of the index against the reference computation
# ---------------------------------------------------------------------------

def test_randomized_sheet_queries_match_full_table(app):
    rng = random.Random(20261130)
    n, sheet_size = 150, 3
    rows = []
    for i in range(n):
        rows.append(
            {
                "segment_id": f"G{i:04d}",
                "sheet_no": f"T{i // sheet_size:04d}",
                # Duplicate p values on purpose to exercise tie handling.
                "p_value": rng.choice([0.001, 0.005, 0.01, 0.02, 0.05, 0.2, 0.8])
                if rng.random() < 0.4 else rng.random(),
                "row_order": i,
            }
        )
    with app.app_context():
        conn = get_db()
        services.import_segments(conn, rows)

        def check_all_sheets():
            judgment = services.compute_current(conn)
            by_sheet = {}
            for verdict in judgment["segments"]:
                by_sheet.setdefault(verdict.sheet_no, []).append(verdict)
            nonsig = [
                v.rank for v in judgment["segments"]
                if v.rank is not None and v.state == "non_significant"
            ]
            want_cut = min(nonsig) if nonsig else None
            for sheet_no, expected in by_sheet.items():
                got = holm_index.sheet_judgment(conn, sheet_no)
                assert got["total_tests"] == judgment["total_tests"]
                assert got["available_count"] == judgment["available_count"]
                assert got["missing_count"] == judgment["missing_count"]
                assert got["first_failure_rank"] == want_cut
                for want in expected:
                    g = next(
                        v for v in got["segments"] if v.segment_id == want.segment_id
                    )
                    assert g.state == want.state
                    assert g.rank == want.rank
                    assert g.threshold == want.threshold
                    assert g.row_order == want.row_order

        check_all_sheets()
        sheets = random.Random(7).sample([f"T{i:04d}" for i in range(n // sheet_size)], 12)
        for sheet_no in sheets:
            services.withdraw_sheet(conn, sheet_no, "随机化回归")
            check_all_sheets()
