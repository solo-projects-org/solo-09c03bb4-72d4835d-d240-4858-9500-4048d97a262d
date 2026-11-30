import io
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app import create_app  # noqa: E402
from app.db import get_db, init_db  # noqa: E402


SAMPLE_CSV = (
    "路段编号,检验单号,单侧p值\n"
    "R001,S1,0.001\n"
    "R002,S1,0.002\n"
    "R003,S1,0.004\n"
    "R004,S2,0.007\n"
    "R005,S2,0.030\n"
    "R006,S3,0.090\n"
    "R007,S3,0.300\n"
    "R008,S4,0.600\n"
)


@pytest.fixture()
def app(tmp_path):
    db_path = tmp_path / "test.db"
    application = create_app({"TESTING": True, "DB_PATH": str(db_path)})
    init_db(str(db_path))
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def imported_client(client):
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(SAMPLE_CSV.encode("utf-8")), "trial.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201
    return client


def _states(payload):
    return {s["segment_id"]: s["state"] for s in payload["segments"]}
