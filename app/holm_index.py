"""Persistent query index for per-sheet Holm judgments.

The full-table judgment (:func:`app.holm.holm_judgment`) re-sorts every segment
on each call.  A statistician who only holds one inspection sheet number should
not pay for that: this module keeps a small index inside the same SQLite
database so a sheet query reads only that sheet's rows plus O(log N) index
records per segment.

Structures (all created by ``schema.sql``, populated here):

``holm_positions``
    Static map ``segment_id -> pos`` where ``pos`` is the 1-based position in
    the global ordering by ``(p_value, row_order)``.  Equal p values therefore
    keep the original table row order, exactly like the full-table sort.  The
    map is written once at import (or migration) and never updated afterwards.

``holm_bit``
    Fenwick tree (binary indexed tree) over positions.  ``cnt`` at index ``i``
    covers the ``lowbit(i)`` positions ending at ``i``; a position counts 1
    while its evidence participates and 0 once withdrawn.  The Holm rank of a
    position is the prefix sum ``sum(cnt[1..pos])`` — reading ``O(log N)`` rows.

``holm_seg``
    Lazy-propagation segment tree over positions used to find the Holm
    step-down cut (the first ordered p value that fails its threshold) without
    scanning the table.  For position ``i`` let ``R_i`` be the highest rank at
    which its p value would fail, i.e. the largest ``r`` with
    ``p_i > alpha/(m - r + 1)`` — computed once at build time with the exact
    same floating-point expression as :func:`app.holm.holm_judgment`, so the
    two always agree.  A participating position fails iff
    ``rank_i <= R_i``, i.e. iff ``v_i = R_i - rank_i >= 0``.  Each node stores
    the maximum ``v`` over participating leaves in its range (NULL when none)
    plus a lazy increment: withdrawing position ``p`` lowers every later rank
    by one, which is a single range-add of ``+1`` over ``(p, N]`` touching
    ``O(log N)`` nodes.  The leftmost failing position is found by descending
    from the root, carrying the accumulated lazy value — read-only, ``O(log
    N)`` rows.

Withdrawal updates both trees inside the same transaction as the erratum
insert, so the index and the statistical state visible to sheet queries take
effect together; if the write fails the transaction rolls back and queries keep
seeing the last committed state.  Retained segments never have ranks or
thresholds written back row by row — only ``O(log N)`` index nodes change per
withdrawn segment.
"""

import json

from .holm import DEFAULT_ALPHA, SegmentVerdict

# Node id of the segment-tree root; children of node ``i`` are ``2*i`` and
# ``2*i + 1`` and every node stores its covered ``[lo, hi]`` range explicitly.
ROOT = 1


# ---------------------------------------------------------------------------
# Small helpers (each records how many index rows it touched in ``stats``)
# ---------------------------------------------------------------------------

def _count(stats, key, n=1):
    if stats is not None:
        stats[key] = stats.get(key, 0) + n


def _read_meta(conn, stats=None):
    rows = conn.execute("SELECT key, value FROM holm_meta").fetchall()
    _count(stats, "meta_rows", len(rows))
    if not rows:
        return None
    data = {row["key"]: row["value"] for row in rows}
    return {"m": int(data["m"]), "alpha": float(data["alpha"])}


def max_failing_rank(p_value, m, alpha=DEFAULT_ALPHA):
    """Highest rank ``r`` in ``[1, m]`` where ``p_value`` fails its threshold.

    Uses the identical comparison as the full-table Holm computation
    (``p_value > alpha / (m - r + 1)``).  The predicate is monotone in ``r``
    (the threshold only grows), so binary search is exact.  Returns 0 when the
    p value already passes at rank 1.
    """
    lo, hi = 0, m
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if p_value > alpha / (m - mid + 1):
            lo = mid
        else:
            hi = mid - 1
    return lo


# ---------------------------------------------------------------------------
# Fenwick tree (participating counts -> Holm ranks)
# ---------------------------------------------------------------------------

def bit_prefix_sum(conn, pos, stats=None):
    """Number of participating positions in ``[1, pos]`` (= Holm rank)."""
    total = 0
    while pos > 0:
        row = conn.execute(
            "SELECT cnt FROM holm_bit WHERE idx = ?", (pos,)
        ).fetchone()
        _count(stats, "bit_rows")
        total += row["cnt"]
        pos -= pos & -pos
    return total


def _bit_add(conn, pos, delta, size):
    while pos <= size:
        conn.execute(
            "UPDATE holm_bit SET cnt = cnt + ? WHERE idx = ?", (delta, pos)
        )
        pos += pos & -pos


# ---------------------------------------------------------------------------
# Lazy segment tree (first-failure position of the Holm step-down)
# ---------------------------------------------------------------------------

def _seg_cover(conn, node, delta):
    """Apply a pending increment to a fully covered node (NULL stays NULL)."""
    conn.execute(
        "UPDATE holm_seg SET maxv = maxv + :delta, lazy = lazy + :delta "
        "WHERE node = :node",
        {"delta": delta, "node": node},
    )


def _seg_push(conn, node):
    row = conn.execute(
        "SELECT lazy FROM holm_seg WHERE node = ?", (node,)
    ).fetchone()
    lazy = row["lazy"]
    if lazy:
        conn.execute(
            "UPDATE holm_seg SET maxv = maxv + :lazy, lazy = lazy + :lazy "
            "WHERE node IN (:left, :right)",
            {"lazy": lazy, "left": 2 * node, "right": 2 * node + 1},
        )
        conn.execute("UPDATE holm_seg SET lazy = 0 WHERE node = ?", (node,))


def _seg_recalc(conn, node):
    children = conn.execute(
        "SELECT cnt, maxv FROM holm_seg WHERE node IN (?, ?)",
        (2 * node, 2 * node + 1),
    ).fetchall()
    cnt = sum(c["cnt"] for c in children)
    values = [c["maxv"] for c in children if c["maxv"] is not None]
    maxv = max(values) if values else None
    conn.execute(
        "UPDATE holm_seg SET cnt = ?, maxv = ? WHERE node = ?",
        (cnt, maxv, node),
    )


def _seg_range_add(conn, node, lo, hi, qlo, qhi, delta):
    """Add ``delta`` to every leaf value in the intersection of [qlo, qhi]."""
    if qlo <= lo and hi <= qhi:
        _seg_cover(conn, node, delta)
        return
    _seg_push(conn, node)
    mid = (lo + hi) // 2
    if qlo <= mid:
        _seg_range_add(conn, 2 * node, lo, mid, qlo, qhi, delta)
    if qhi > mid:
        _seg_range_add(conn, 2 * node + 1, mid + 1, hi, qlo, qhi, delta)
    _seg_recalc(conn, node)


def _seg_remove_leaf(conn, node, lo, hi, pos):
    """Mark the leaf at ``pos`` as no longer participating."""
    if lo == hi:
        conn.execute(
            "UPDATE holm_seg SET cnt = 0, maxv = NULL, lazy = 0 WHERE node = ?",
            (node,),
        )
        return
    _seg_push(conn, node)
    mid = (lo + hi) // 2
    if pos <= mid:
        _seg_remove_leaf(conn, 2 * node, lo, mid, pos)
    else:
        _seg_remove_leaf(conn, 2 * node + 1, mid + 1, hi, pos)
    _seg_recalc(conn, node)


def seg_first_failure(conn, stats=None):
    """Position of the first ordered p value failing its threshold, or None.

    Read-only: ancestor lazy values are carried down the descent instead of
    being pushed, so a query never writes to the index.
    """
    row = conn.execute(
        "SELECT lo, hi, maxv, lazy FROM holm_seg WHERE node = ?", (ROOT,)
    ).fetchone()
    _count(stats, "seg_rows")
    if row is None or row["maxv"] is None or row["maxv"] < 0:
        return None
    carry = 0
    node = ROOT
    lo, hi = row["lo"], row["hi"]
    lazy = row["lazy"]
    while lo != hi:
        carry += lazy  # children's stored maxv excludes this pending increment
        mid = (lo + hi) // 2
        left = conn.execute(
            "SELECT maxv, lazy FROM holm_seg WHERE node = ?", (2 * node,)
        ).fetchone()
        _count(stats, "seg_rows")
        left_max = left["maxv"]
        if left_max is not None and left_max + carry >= 0:
            node, hi = 2 * node, mid
            lazy = left["lazy"]
        else:
            right = conn.execute(
                "SELECT lazy FROM holm_seg WHERE node = ?", (2 * node + 1,)
            ).fetchone()
            _count(stats, "seg_rows")
            node, lo = 2 * node + 1, mid + 1
            lazy = right["lazy"]
    return lo


# ---------------------------------------------------------------------------
# Build / migrate
# ---------------------------------------------------------------------------

def build_index(conn, alpha=DEFAULT_ALPHA):
    """(Re)build positions, Fenwick tree and segment tree from ``segments``.

    Caller must hold a write transaction; nothing is committed here.  All
    positions start as participating — callers replay withdrawals afterwards
    when migrating a database that already has errata.
    """
    ordered = [
        row["segment_id"]
        for row in conn.execute(
            "SELECT segment_id FROM segments ORDER BY p_value, row_order"
        ).fetchall()
    ]
    size = len(ordered)

    conn.execute("DELETE FROM holm_positions")
    conn.execute("DELETE FROM holm_bit")
    conn.execute("DELETE FROM holm_seg")
    conn.execute("DELETE FROM holm_meta")

    conn.executemany(
        "INSERT INTO holm_positions (segment_id, pos) VALUES (?, ?)",
        [(segment_id, pos) for pos, segment_id in enumerate(ordered, start=1)],
    )

    if size:
        # Fenwick build from the all-ones array in O(N).
        bit = [0] * (size + 1)
        for i in range(1, size + 1):
            bit[i] = 1
        for i in range(1, size + 1):
            j = i + (i & -i)
            if j <= size:
                bit[j] += bit[i]
        conn.executemany(
            "INSERT INTO holm_bit (idx, cnt) VALUES (?, ?)",
            [(i, bit[i]) for i in range(1, size + 1)],
        )

        p_by_id = {
            row["segment_id"]: row["p_value"]
            for row in conn.execute("SELECT segment_id, p_value FROM segments")
        }
        # Leaf value v_i = R_i - rank_i; initially every position participates
        # so rank_i == pos.
        leaf_value = {
            pos: max_failing_rank(p_by_id[segment_id], size, alpha) - pos
            for pos, segment_id in enumerate(ordered, start=1)
        }
        rows = []

        def _build(node, lo, hi):
            if lo == hi:
                cnt, maxv = 1, leaf_value[lo]
            else:
                mid = (lo + hi) // 2
                left_cnt, left_max = _build(2 * node, lo, mid)
                right_cnt, right_max = _build(2 * node + 1, mid + 1, hi)
                cnt = left_cnt + right_cnt
                candidates = [v for v in (left_max, right_max) if v is not None]
                maxv = max(candidates) if candidates else None
            rows.append((node, lo, hi, cnt, maxv, 0))
            return cnt, maxv

        _build(ROOT, 1, size)
        conn.executemany(
            "INSERT INTO holm_seg (node, lo, hi, cnt, maxv, lazy) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    conn.executemany(
        "INSERT INTO holm_meta (key, value) VALUES (?, ?)",
        [("m", str(size)), ("alpha", repr(alpha))],
    )


def ensure_index(conn):
    """Build the query index when an existing database predates it.

    Idempotent and transactional: safe to run on every startup and safe when
    two workers race — the whole check-and-build runs in one immediate
    transaction, so a concurrent builder either sees no index or the finished
    one.  Withdrawals already on the books are replayed so the index matches
    the published statistical state.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _read_meta(conn) is not None:
            conn.execute("COMMIT")
            return False  # index already built
        has_segments = conn.execute("SELECT 1 FROM segments LIMIT 1").fetchone()
        if has_segments is None:
            conn.execute("COMMIT")
            return False  # empty database; the import path builds the index
        build_index(conn)
        for row in conn.execute(
            "SELECT affected_segments FROM withdrawals ORDER BY id"
        ).fetchall():
            segment_ids = [
                seg["segment_id"] for seg in json.loads(row["affected_segments"])
            ]
            positions = positions_for(conn, segment_ids)
            apply_withdrawal(conn, positions.values())
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def positions_for(conn, segment_ids):
    ids = list(segment_ids)
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT segment_id, pos FROM holm_positions WHERE segment_id IN ({placeholders})",
        ids,
    ).fetchall()
    return {row["segment_id"]: row["pos"] for row in rows}


# ---------------------------------------------------------------------------
# Withdrawal: O(log N) index-node writes per withdrawn segment
# ---------------------------------------------------------------------------

def apply_withdrawal(conn, positions):
    """Remove the given positions from the index (evidence withdrawn).

    For each withdrawn position this performs one Fenwick update, one suffix
    range-add and one leaf removal — ``O(log N)`` index rows each.  Ranks and
    thresholds of retained segments are derived at query time and are never
    written back row by row.
    """
    meta = _read_meta(conn)
    size = meta["m"]
    for pos in sorted(positions):
        if pos < size:
            _seg_range_add(conn, ROOT, 1, size, pos + 1, size, 1)
        _seg_remove_leaf(conn, ROOT, 1, size, pos)
        _bit_add(conn, pos, -1, size)


# ---------------------------------------------------------------------------
# Per-sheet current judgment (the fast path)
# ---------------------------------------------------------------------------

def sheet_judgment(conn, sheet_no):
    """Current Holm judgment for one inspection sheet, read from the index.

    Reads only the sheet's own segment rows plus ``O(log N)`` index records
    per segment (Fenwick prefix sums for the rank, one segment-tree descent
    for the step-down cut).  Raises :class:`LookupError` when nothing was
    imported yet or the sheet number is unknown.  The caller is responsible
    for running this inside a read transaction so every statement observes
    the same committed snapshot.
    """
    stats = {}
    meta = _read_meta(conn, stats)
    if meta is None:
        raise LookupError("尚未导入试验原表，无法查单。")
    m, alpha = meta["m"], meta["alpha"]

    rows = conn.execute(
        "SELECT segment_id, p_value, row_order FROM segments "
        "WHERE sheet_no = ? ORDER BY row_order",
        (sheet_no,),
    ).fetchall()
    _count(stats, "sheet_rows", len(rows))
    if not rows:
        raise LookupError(f"原表中不存在检验单号 {sheet_no!r}，无法查单。")

    positions = positions_for(conn, [row["segment_id"] for row in rows])
    _count(stats, "position_rows", len(positions))

    available = bit_prefix_sum(conn, m, stats)
    failure_pos = seg_first_failure(conn, stats)
    failure_rank = (
        bit_prefix_sum(conn, failure_pos, stats) if failure_pos is not None else None
    )

    verdicts = []
    for row in rows:
        pos = positions[row["segment_id"]]
        upto = bit_prefix_sum(conn, pos, stats)
        before = bit_prefix_sum(conn, pos - 1, stats)
        if upto == before:
            verdicts.append(
                SegmentVerdict(
                    segment_id=row["segment_id"],
                    sheet_no=sheet_no,
                    p_value=row["p_value"],
                    state="missing",
                    rank=None,
                    threshold=None,
                    row_order=row["row_order"],
                )
            )
            continue
        rank = upto
        threshold = alpha / (m - rank + 1)
        significant = failure_rank is None or rank < failure_rank
        verdicts.append(
            SegmentVerdict(
                segment_id=row["segment_id"],
                sheet_no=sheet_no,
                p_value=row["p_value"],
                state="significant" if significant else "non_significant",
                rank=rank,
                threshold=threshold,
                row_order=row["row_order"],
            )
        )

    return {
        "sheet_no": sheet_no,
        "total_tests": m,
        "alpha": alpha,
        "available_count": available,
        "missing_count": m - available,
        "first_failure_rank": failure_rank,
        "segments": verdicts,
        "index_reads": stats,
    }
