from pathlib import Path
import sys

import pytest


BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import database  # noqa: E402
import main  # noqa: E402
from models import ClaimedOutput, ToolCallRequest, VerifyRequest  # noqa: E402


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "receipts.db")
    database.init_db()


def call(tool_name, tool_input, session_id="session-a"):
    return main.call_tool(
        ToolCallRequest(session_id=session_id, tool_name=tool_name, tool_input=tool_input)
    )


def test_counts_calls_per_tool_busiest_first(isolated_database):
    call("write_file", {"path": "/tmp/a", "content": "x"})
    call("write_file", {"path": "/tmp/b", "content": "y"})
    call("http_fetch", {"url": "https://example.test"})

    stats = main.get_tool_statistics()

    assert [(s["tool_name"], s["calls"]) for s in stats] == [("write_file", 2), ("http_fetch", 1)]
    assert all(s["last_seen"] for s in stats)


def test_contradicted_claims_show_against_their_tool(isolated_database):
    receipt = call("write_file", {"path": "/tmp/a", "content": "x"})
    main.verify(VerifyRequest(
        session_id="session-a",
        claimed_outputs=[ClaimedOutput(
            receipt_id=receipt["id"], tool_name="write_file", output={"status": "lied"},
        )],
    ))

    [row] = main.get_tool_statistics()
    assert (row["contradicted"], row["verified"], row["tampered"]) == (1, 0, 0)


def test_empty_ledger_returns_no_rows(isolated_database):
    assert main.get_tool_statistics() == []
