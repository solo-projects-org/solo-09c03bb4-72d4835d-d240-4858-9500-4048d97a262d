"""CSV parsing and validation for the original trial table.

The frozen table has three business columns:
  - unique road segment number
  - inspection sheet number (a sheet may cover many segments)
  - one-sided p value

Both English and Chinese headers are accepted. Whitespace around fields and a
UTF-8 BOM are tolerated; everything else is validated strictly so a bad file
never partially lands in the database.
"""

import csv
import io

from .errors import CsvValidationError

HEADER_ALIASES = {
    "segment_id": {"segment_id", "路段编号", "路段", "segment"},
    "sheet_no": {"sheet_no", "检验单号", "单号", "sheet"},
    "p_value": {"p_value", "p值", "p", "p_value_one_sided", "单侧p值"},
}

STATE_LABELS = {
    "significant": "显著",
    "non_significant": "不显著",
    "missing": "缺测（证据撤回）",
}


def parse_trial_csv(file_stream):
    """Parse an uploaded CSV stream into validated rows.

    Returns a list of dicts with keys ``segment_id``, ``sheet_no``,
    ``p_value``, preserving file order. Raises :class:`CsvValidationError`
    with a Chinese message on any structural or semantic problem.
    """
    try:
        raw = file_stream.read()
    except Exception as exc:  # pragma: no cover - defensive
        raise CsvValidationError(f"读取上传文件失败：{exc}")

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig")
    else:
        raw = raw.lstrip("﻿")

    reader = csv.reader(io.StringIO(raw))
    try:
        header = next(reader)
    except StopIteration:
        raise CsvValidationError("CSV 文件为空，缺少表头。")

    header = [h.strip() for h in header]
    col_index = {}
    for canonical, aliases in HEADER_ALIASES.items():
        matches = [i for i, name in enumerate(header) if name.lower() in aliases]
        if not matches:
            raise CsvValidationError(
                f"表头缺少必要列：{canonical}（可用表头：路段编号 / 检验单号 / 单侧p值）。"
            )
        if len(matches) > 1:
            raise CsvValidationError(f"表头中存在重复的列：{canonical}。")
        col_index[canonical] = matches[0]

    rows = []
    seen_segments = set()
    line_no = 1
    for raw_row in reader:
        line_no += 1
        if not raw_row or all((cell or "").strip() == "" for cell in raw_row):
            continue  # tolerate blank lines
        if len(raw_row) != len(header):
            raise CsvValidationError(
                f"第 {line_no} 行有 {len(raw_row)} 列，与表头的 {len(header)} 列不一致。"
            )

        segment_id = raw_row[col_index["segment_id"]].strip()
        sheet_no = raw_row[col_index["sheet_no"]].strip()
        p_text = raw_row[col_index["p_value"]].strip()

        if not segment_id:
            raise CsvValidationError(f"第 {line_no} 行的路段编号为空。")
        if not sheet_no:
            raise CsvValidationError(f"第 {line_no} 行的检验单号为空。")
        if segment_id in seen_segments:
            raise CsvValidationError(f"路段编号重复：{segment_id}（第 {line_no} 行）。")
        try:
            p_value = float(p_text)
        except ValueError:
            raise CsvValidationError(
                f"第 {line_no} 行的单侧 p 值不是数字：{p_text!r}。"
            )
        if not (0.0 <= p_value <= 1.0):
            raise CsvValidationError(
                f"第 {line_no} 行的 p 值超出 [0, 1] 范围：{p_value}。"
            )

        seen_segments.add(segment_id)
        rows.append(
            {
                "segment_id": segment_id,
                "sheet_no": sheet_no,
                "p_value": p_value,
                "row_order": len(rows),
            }
        )

    if not rows:
        raise CsvValidationError("CSV 文件没有任何数据行。")
    return rows
