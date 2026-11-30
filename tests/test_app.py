import io
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.db import get_db  # noqa: E402
from app import services  # noqa: E402


def _states(payload):
    return {s["segment_id"]: s["state"] for s in payload["segments"]}


# ---------------------------------------------------------------------------
# Import: freeze the original table
# ---------------------------------------------------------------------------

def test_import_freeze_and_reimport_rejected(imported_client):
    state = imported_client.get("/api/state").get_json()
    assert state["imported"] is True
    assert state["total_tests"] == 8
    assert state["missing_count"] == 0

    repeat = imported_client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(b"segment_id,sheet_no,p_value\nX,S9,0.1\n"), "t.csv")},
        content_type="multipart/form-data",
    )
    assert repeat.status_code == 409
    # Original table untouched.
    state = imported_client.get("/api/state").get_json()
    assert state["total_tests"] == 8


def test_csv_validation_errors_do_not_write(client):
    bad = "路段编号,检验单号,单侧p值\nR001,S1,0.1\nR001,S2,0.2\n"
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(bad.encode()), "bad.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "重复" in resp.get_json()["error"]
    assert client.get("/api/state").get_json()["imported"] is False

    bad_p = "segment_id,sheet_no,p_value\nR001,S1,1.5\n"
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(bad_p.encode()), "bad.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "p 值" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Holm baseline judgment (m fixed at 8)
# ---------------------------------------------------------------------------

def test_baseline_holm_judgment(imported_client):
    state = imported_client.get("/api/state").get_json()
    states = _states(state)
    # m=8, thresholds 0.00625, 0.00714, 0.00833, 0.01000 ...
    # R001..R004 pass; R005 (p=0.03 vs threshold 0.0125) starts the failures.
    for sid in ("R001", "R002", "R003", "R004"):
        assert states[sid] == "significant"
    for sid in ("R005", "R006", "R007", "R008"):
        assert states[sid] == "non_significant"
    assert state["total_tests"] == 8


# ---------------------------------------------------------------------------
# Withdrawal: evidence withdrawn vs correction change, m stays fixed
# ---------------------------------------------------------------------------

def test_withdraw_splits_two_categories_and_keeps_m(imported_client):
    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "仪器校准异常"}
    )
    assert resp.status_code == 201
    erratum = resp.get_json()["erratum"]

    assert [s["segment_id"] for s in erratum["withdrawn_significant"]] == [
        "R001", "R002", "R003"
    ]
    assert erratum["withdrawn_nonsignificant"] == []
    # R004 keeps its evidence but loses significance through re-correction.
    assert [c["segment_id"] for c in erratum["changed_significant"]] == ["R004"]
    assert erratum["total_tests"] == 8
    assert erratum["missing_count"] == 3

    state = imported_client.get("/api/state").get_json()
    states = _states(state)
    assert states["R001"] == states["R002"] == states["R003"] == "missing"
    assert states["R004"] == "non_significant"
    assert state["missing_count"] == 3
    assert state["available_count"] == 5
    assert state["total_tests"] == 8  # missing still counts toward m


def test_second_withdrawal_uses_pre_entry_baseline(imported_client):
    imported_client.post("/api/withdraw", json={"sheet_no": "S1", "reason": "r1"})
    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S2", "reason": "r2"}
    )
    assert resp.status_code == 201
    erratum = resp.get_json()["erratum"]
    # R004/R005 were already non-significant before this entry -> evidence list,
    # not correction-change list.
    assert sorted(s["segment_id"] for s in erratum["withdrawn_nonsignificant"]) == [
        "R004", "R005"
    ]
    assert erratum["withdrawn_significant"] == []
    assert erratum["changed_significant"] == []
    assert erratum["missing_count"] == 5
    assert erratum["total_tests"] == 8


def test_repeated_withdrawal_returns_original_erratum(imported_client):
    first = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "first"}
    ).get_json()["erratum"]
    second = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "second attempt"}
    ).get_json()["erratum"]

    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    assert second["reason"] == "first"  # original erratum preserved

    ledger = imported_client.get("/api/withdrawals").get_json()["withdrawals"]
    assert len(ledger) == 1


def test_lookup_old_erratum_by_sheet(imported_client):
    created = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "r"}
    ).get_json()["erratum"]
    found = imported_client.get("/api/sheets/S1").get_json()["erratum"]
    assert found["id"] == created["id"]

    missing = imported_client.get("/api/sheets/NOPE")
    assert missing.status_code == 404


def test_unknown_sheet_and_missing_reason_are_rejected(imported_client):
    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S999", "reason": "x"}
    )
    assert resp.status_code == 400
    assert "不存在" in resp.get_json()["error"]

    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": ""}
    )
    assert resp.status_code == 400

    # Nothing was written.
    assert imported_client.get("/api/state").get_json()["missing_count"] == 0


def test_failure_rolls_back_and_keeps_last_judgment(imported_client, monkeypatch):
    before = imported_client.get("/api/state").get_json()

    calls = {"n": 0}
    real_holm = services.holm_judgment

    def flaky_holm(segments, missing_ids, alpha):
        calls["n"] += 1
        if calls["n"] == 2:  # baseline (call 1) succeeds, post-entry fails
            raise RuntimeError("simulated storage failure")
        return real_holm(segments, missing_ids, alpha)

    monkeypatch.setattr(services, "holm_judgment", flaky_holm)
    resp = imported_client.post(
        "/api/withdraw", json={"sheet_no": "S1", "reason": "rollback test"}
    )
    assert resp.status_code == 400
    assert "沿用上次判定" in resp.get_json()["error"]

    after = imported_client.get("/api/state").get_json()
    assert after["segments"] == before["segments"]
    assert after["missing_count"] == 0
    assert imported_client.get("/api/withdrawals").get_json()["withdrawals"] == []


# ---------------------------------------------------------------------------
# HTML pages render end-to-end
# ---------------------------------------------------------------------------

def test_html_pages_render(imported_client):
    assert imported_client.get("/").status_code == 200
    assert imported_client.get("/import").status_code == 200
    assert imported_client.get("/withdrawals").status_code == 200

    imported_client.post(
        "/withdraw", data={"sheet_no": "S1", "reason": "页面流程测试"},
        follow_redirects=True,
    )
    detail = imported_client.get("/withdrawals/1")
    assert detail.status_code == 200
    text = detail.get_data(as_text=True)
    assert "因证据撤回而不再显著" in text
    assert "因校正结果改变而不再显著" in text
    assert "R001" in text and "R004" in text

    sheet_redirect = imported_client.get("/sheets/S1", follow_redirects=True)
    assert sheet_redirect.status_code == 200
    assert "页面流程测试" in sheet_redirect.get_data(as_text=True)


def test_tie_break_is_deterministic(app, client):
    csv_data = (
        "segment_id,sheet_no,p_value\n"
        "A,S1,0.01\nB,S1,0.01\nC,S2,0.9\n"
    )
    client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(csv_data.encode()), "t.csv")},
        content_type="multipart/form-data",
    )
    payload = client.get("/api/state").get_json()
    ranks = {s["segment_id"]: s["rank"] for s in payload["segments"]}
    assert ranks == {"A": 1, "B": 2, "C": 3}
