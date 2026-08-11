import csv
import io
import json
from pathlib import Path
import sys

import pytest


BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import database  # noqa: E402
import main  # noqa: E402
from models import ToolCallRequest  # noqa: E402


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "receipts.db")
    database.init_db()


def record(session_id, content="hello"):
    return main.call_tool(
        ToolCallRequest(
            session_id=session_id,
            tool_name="write_file",
            tool_input={"path": "/tmp/out.txt", "content": content},
        )
    )


def test_csv_export_has_one_row_per_receipt(isolated_database):
    record("session-a", "one")
    record("session-a", "two")

    resp = main.export_receipts()
    rows = list(csv.DictReader(io.StringIO(resp.body.decode())))

    assert resp.media_type == "text/csv"
    assert "attachment" in resp.headers["content-disposition"]
    assert len(rows) == 2
    assert {r["session_id"] for r in rows} == {"session-a"}
    # base64 Ed25519 signature: 64 raw bytes -> 88 chars
    assert all(len(r["signature"]) == 88 for r in rows)
    assert all(r["sig_alg"] == "ed25519" for r in rows)


def test_export_never_leaks_raw_payloads(isolated_database):
    record("session-a", "secret-content")
    body = main.export_receipts().body.decode()
    assert "secret-content" not in body


def test_export_filters_by_session(isolated_database):
    record("session-a")
    record("session-b")

    rows = json.loads(main.export_receipts(format="json", session_id="session-b").body)

    assert [r["session_id"] for r in rows] == ["session-b"]


def test_export_rejects_unknown_format(isolated_database):
    with pytest.raises(Exception) as exc:
        main.export_receipts(format="xlsx")
    assert exc.value.status_code == 400
