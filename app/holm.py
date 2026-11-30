"""Holm step-down correction.

The original number of tests ``m`` is always derived from the *full* trial table.
Segments whose evidence has been withdrawn are treated as missing measurements:
their p values do not take part in the ordered Holm tests, but they still count
toward ``m``. At rank j (1-based, over the available p values only) the Holm
threshold is therefore alpha / (m - j + 1).
"""

from dataclasses import dataclass

DEFAULT_ALPHA = 0.05


@dataclass
class SegmentVerdict:
    segment_id: str
    sheet_no: str
    p_value: float
    state: str                 # "significant" | "non_significant" | "missing"
    rank: int | None = None    # rank among available p values (1-based)
    threshold: float | None = None  # Holm threshold at that rank
    row_order: int | None = None

    def to_dict(self):
        return {
            "segment_id": self.segment_id,
            "sheet_no": self.sheet_no,
            "p_value": self.p_value,
            "state": self.state,
            "rank": self.rank,
            "threshold": self.threshold,
            "row_order": self.row_order,
        }


def holm_judgment(segments, missing_ids, alpha=DEFAULT_ALPHA):
    """Return the current Holm judgment for every original segment.

    Parameters
    ----------
    segments: iterable of dict-like rows with keys
              ``segment_id``, ``sheet_no``, ``p_value``, ``row_order``.
    missing_ids: set of ``segment_id`` values whose evidence was withdrawn.
    alpha: family-wise significance level (default 0.05).

    Returns a dict with:
      total_tests       -- m, the original number of tests (fixed)
      alpha             -- significance level
      available_count   -- number of p values actually tested
      missing_count     -- number of missing measurements
      segments          -- list[SegmentVerdict] in original row order
      by_id             -- mapping segment_id -> SegmentVerdict
    """
    all_rows = list(segments)
    total_tests = len(all_rows)
    missing_set = set(missing_ids)

    available = [r for r in all_rows if r["segment_id"] not in missing_set]
    # Deterministic ordering: ascending p, original row order breaks ties.
    ordered = sorted(available, key=lambda r: (r["p_value"], r["row_order"]))

    thresholds = {}
    # Holm step-down: find the first ordered p value that fails its threshold;
    # it and every later rank are non-significant.
    first_failure = None
    for j, row in enumerate(ordered, start=1):
        threshold = alpha / (total_tests - j + 1)
        thresholds[row["segment_id"]] = threshold
        if first_failure is None and row["p_value"] > threshold:
            first_failure = j

    by_id = {}
    for j, row in enumerate(ordered, start=1):
        significant = first_failure is None or j < first_failure
        by_id[row["segment_id"]] = SegmentVerdict(
            segment_id=row["segment_id"],
            sheet_no=row["sheet_no"],
            p_value=row["p_value"],
            state="significant" if significant else "non_significant",
            rank=j,
            threshold=thresholds[row["segment_id"]],
            row_order=row["row_order"],
        )

    for row in all_rows:
        sid = row["segment_id"]
        if sid in missing_set:
            by_id[sid] = SegmentVerdict(
                segment_id=sid,
                sheet_no=row["sheet_no"],
                p_value=row["p_value"],
                state="missing",
                rank=None,
                threshold=None,
                row_order=row["row_order"],
            )

    result = [by_id[row["segment_id"]] for row in all_rows]
    return {
        "total_tests": total_tests,
        "alpha": alpha,
        "available_count": len(ordered),
        "missing_count": len(missing_set),
        "segments": result,
        "by_id": by_id,
    }
