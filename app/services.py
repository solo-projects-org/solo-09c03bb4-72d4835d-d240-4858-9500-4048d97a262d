"""Service layer: frozen import, current Holm judgments, withdrawal/errata flow.

Design points required by the workflow:

* The original table is frozen after the first import; withdrawals never touch
  the ``segments`` table.
* Every withdrawal is judged against the *pre-entry* judgment ("baseline"), and
  is recorded as an erratum together with the full before/after snapshots, so
  the withdrawal and the erratum take effect as one atomic operation.
* Withdrawn segments become missing measurements but still count toward the
  original total number of tests (``m`` in the Holm correction).
* Repeated withdrawal of the same sheet returns the original erratum instead of
  creating a new one.
* Any failure rolls the transaction back, leaving the last published judgment
  in place.
"""

import json
from datetime import datetime, timezone

from . import holm_index
from .db import get_db
from .errors import AlreadyImportedError, ServiceError, WithdrawalError
from .holm import DEFAULT_ALPHA, holm_judgment

ALPHA = DEFAULT_ALPHA


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

def _all_segments(conn):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT segment_id, sheet_no, p_value, row_order "
            "FROM segments ORDER BY row_order"
        ).fetchall()
    ]


def has_imported(conn):
    return conn.execute("SELECT 1 FROM segments LIMIT 1").fetchone() is not None


def current_missing_ids(conn):
    ids = set()
    rows = conn.execute(
        "SELECT affected_segments FROM withdrawals ORDER BY id"
    ).fetchall()
    for row in rows:
        for seg in json.loads(row["affected_segments"]):
            ids.add(seg["segment_id"])
    return ids


def compute_current(conn):
    segments = _all_segments(conn)
    missing = current_missing_ids(conn)
    return holm_judgment(segments, missing, alpha=ALPHA)


def list_withdrawals(conn):
    rows = conn.execute("SELECT * FROM withdrawals ORDER BY id").fetchall()
    return [_hydrate_withdrawal(row) for row in rows]


def get_withdrawal_by_sheet(conn, sheet_no):
    row = conn.execute(
        "SELECT * FROM withdrawals WHERE sheet_no = ?", (sheet_no,)
    ).fetchone()
    return _hydrate_withdrawal(row) if row else None


def _hydrate_withdrawal(row):
    data = dict(row)
    for key in (
        "affected_segments",
        "withdrawn_significant",
        "withdrawn_nonsignificant",
        "changed_significant",
        "baseline_snapshot",
        "resulting_snapshot",
    ):
        data[key] = json.loads(data[key])
    return data


def _snapshot(judgment):
    # Iterate the row-ordered segment list so the audit table follows the
    # original table order rather than the Holm ranking order.
    return {
        verdict.segment_id: verdict.to_dict()
        for verdict in judgment["segments"]
    }


# ---------------------------------------------------------------------------
# Frozen import
# ---------------------------------------------------------------------------

def import_segments(conn, rows):
    """Insert the original trial rows once. Re-import is rejected."""
    if has_imported(conn):
        raise AlreadyImportedError(
            "原表已导入并固定，不能重复导入；如需重导请先执行 flask reset-db。"
        )
    try:
        with conn:
            conn.executemany(
                "INSERT INTO segments (segment_id, sheet_no, p_value, row_order) "
                "VALUES (:segment_id, :sheet_no, :p_value, :row_order)",
                rows,
            )
            # Build the per-sheet query index in the same transaction so the
            # table and the index are never visible apart.
            holm_index.build_index(conn, alpha=ALPHA)
    except Exception as exc:
        raise AlreadyImportedError(f"写入原表失败，事务已回滚：{exc}")


# ---------------------------------------------------------------------------
# Per-sheet current judgment (reads the query index, never the whole table)
# ---------------------------------------------------------------------------

def query_sheet(conn, sheet_no):
    """Current judgment for one inspection sheet, served from the index.

    The caller wraps this in :func:`app.db.read_snapshot`, so every read sees
    the same committed state.  Raises :class:`ServiceError` (404) for unknown
    sheet numbers.
    """
    sheet_no = (sheet_no or "").strip()
    if not sheet_no:
        raise ServiceError("检验单号不能为空。", 400)
    try:
        return holm_index.sheet_judgment(conn, sheet_no)
    except LookupError as exc:
        raise ServiceError(str(exc), 404)


# ---------------------------------------------------------------------------
# Withdrawal + erratum (one atomic operation)
# ---------------------------------------------------------------------------

def withdraw_sheet(conn, sheet_no, reason):
    sheet_no = (sheet_no or "").strip()
    reason = (reason or "").strip()
    if not sheet_no:
        raise WithdrawalError("检验单号不能为空。")
    if not reason:
        raise WithdrawalError("撤回原因（勘误说明）不能为空。")
    if not has_imported(conn):
        raise WithdrawalError("尚未导入试验原表，无法撤回检验单。")

    # Repeated withdrawal: return the original erratum, create nothing new.
    existing = get_withdrawal_by_sheet(conn, sheet_no)
    if existing is not None:
        existing["duplicate"] = True
        return existing

    affected = [
        row
        for row in conn.execute(
            "SELECT segment_id, sheet_no, p_value, row_order "
            "FROM segments WHERE sheet_no = ? ORDER BY row_order",
            (sheet_no,),
        ).fetchall()
    ]
    if not affected:
        raise WithdrawalError(f"原表中不存在检验单号 {sheet_no!r}，无路段可撤回。")
    affected = [dict(r) for r in affected]

    # Baseline = the currently published judgment, i.e. before this entry posts.
    before = compute_current(conn)
    before_by_id = before["by_id"]

    try:
        with conn:
            affected_ids = {r["segment_id"] for r in affected}
            after = holm_judgment(
                _all_segments(conn),
                current_missing_ids(conn) | affected_ids,
                alpha=ALPHA,
            )
            after_by_id = after["by_id"]

            withdrawn_sig, withdrawn_nonsig = [], []
            for seg in affected:
                entry = {
                    "segment_id": seg["segment_id"],
                    "sheet_no": seg["sheet_no"],
                    "p_value": seg["p_value"],
                    "baseline_state": before_by_id[seg["segment_id"]].state,
                }
                if before_by_id[seg["segment_id"]].state == "significant":
                    withdrawn_sig.append(entry)
                else:
                    withdrawn_nonsig.append(entry)

            # Correction change: retained segments whose significance changes
            # solely because the Holm correction was recomputed.
            changed = []
            for sid, verdict_after in after_by_id.items():
                if sid in affected_ids:
                    continue  # these are evidence withdrawals, listed separately
                verdict_before = before_by_id[sid]
                if (
                    verdict_before.state == "significant"
                    and verdict_after.state == "non_significant"
                ):
                    changed.append(
                        {
                            "segment_id": sid,
                            "sheet_no": verdict_after.sheet_no,
                            "p_value": verdict_after.p_value,
                            "baseline_state": verdict_before.state,
                            "resulting_state": verdict_after.state,
                            "baseline_rank": verdict_before.rank,
                            "resulting_rank": verdict_after.rank,
                            "baseline_threshold": verdict_before.threshold,
                            "resulting_threshold": verdict_after.threshold,
                        }
                    )

            record = {
                "sheet_no": sheet_no,
                "reason": reason,
                "created_at": datetime.now(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
                "total_tests": after["total_tests"],
                "missing_count": after["missing_count"],
                "affected_segments": [
                    {"segment_id": r["segment_id"], "p_value": r["p_value"]}
                    for r in affected
                ],
                "withdrawn_significant": withdrawn_sig,
                "withdrawn_nonsignificant": withdrawn_nonsig,
                "changed_significant": changed,
                "baseline_snapshot": _snapshot(before),
                "resulting_snapshot": _snapshot(after),
            }

            conn.execute(
                "INSERT INTO withdrawals (sheet_no, reason, created_at, total_tests, "
                "missing_count, affected_segments, withdrawn_significant, "
                "withdrawn_nonsignificant, changed_significant, baseline_snapshot, "
                "resulting_snapshot) VALUES (:sheet_no, :reason, :created_at, "
                ":total_tests, :missing_count, :affected_segments, "
                ":withdrawn_significant, :withdrawn_nonsignificant, "
                ":changed_significant, :baseline_snapshot, :resulting_snapshot)",
                {**record, **{k: json.dumps(record[k], ensure_ascii=False) for k in (
                    "affected_segments", "withdrawn_significant",
                    "withdrawn_nonsignificant", "changed_significant",
                    "baseline_snapshot", "resulting_snapshot")}},
            )

            # Update the per-sheet query index in the SAME transaction: the
            # erratum and the statistical state served to sheet queries take
            # effect together, and a failure rolls both back so queries keep
            # returning the last committed state.  Only O(log N) index nodes
            # change per withdrawn segment — retained segments never have
            # ranks/thresholds written back row by row.
            holm_index.apply_withdrawal(
                conn,
                holm_index.positions_for(
                    conn, [r["segment_id"] for r in affected]
                ).values(),
            )
    except WithdrawalError:
        raise
    except Exception as exc:
        # Any failure keeps the last published judgment untouched.
        raise WithdrawalError(f"撤回失败，已沿用上次判定：{exc}")

    saved = get_withdrawal_by_sheet(conn, sheet_no)
    saved["duplicate"] = False
    return saved
