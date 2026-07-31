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


def record(session_id="session-a"):
    return main.call_tool(
        ToolCallRequest(
            session_id=session_id,
            tool_name="write_file",
            tool_input={"path": "/tmp/out.txt", "content": "hello"},
        )
    )


def test_intact_receipt_passes(isolated_database):
    receipt = record()
    result = main.check_receipt_integrity(receipt["id"])
    assert result.integrity == "INTACT"
    assert result.signature_valid and result.content_valid


def test_edited_payload_is_tampered(isolated_database):
    receipt = record()
    # Rewrite the raw payload without touching the hash columns — the case the
    # HMAC alone cannot catch.
    with database.get_connection() as conn:
        conn.execute(
            "UPDATE receipts SET tool_output = ? WHERE id = ?",
            ('{"status": "never happened"}', receipt["id"]),
        )

    result = main.check_receipt_integrity(receipt["id"])
    assert result.integrity == "TAMPERED"
    assert result.signature_valid is True
    assert result.content_valid is False


def test_swapped_hash_is_tampered(isolated_database):
    receipt = record()
    with database.get_connection() as conn:
        conn.execute("UPDATE receipts SET output_hash = ? WHERE id = ?", ("0" * 64, receipt["id"]))

    assert main.check_receipt_integrity(receipt["id"]).signature_valid is False


def test_unknown_receipt_404s(isolated_database):
    with pytest.raises(Exception) as exc:
        main.check_receipt_integrity("nope")
    assert exc.value.status_code == 404


def test_integrity_check_does_not_write_a_verdict(isolated_database):
    receipt = record()
    main.check_receipt_integrity(receipt["id"])
    assert database.get_receipt(receipt["id"])["verdict"] is None
