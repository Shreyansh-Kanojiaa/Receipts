"""Hash-chain and signing-key tests at the backend level.

test_signing.py covers the format in isolation. This file covers the thing that
matters operationally: an operator with write access to the SQLite file deleting a
receipt, and whether the backend notices.
"""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import auth  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
from auto_verify import auto_verify  # noqa: E402
from verifier import session_chain_problems  # noqa: E402

from conftest import FakeProxy  # noqa: E402


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "receipts.db")
    database.init_db()


@pytest.fixture
def client(isolated_database):
    database.insert_api_key(
        id="kp", key_hash=auth.hash_key("proxy-key"), label="t",
        role="proxy", created_at=datetime.now(timezone.utc).isoformat(),
    )
    with TestClient(main.app) as c:
        yield c


HEADERS = {"Authorization": "Bearer proxy-key"}


def _record_session(client, proxy, session_id, n=3, close=True):
    """Drive a full proxy-shaped session: genesis, n receipts, close."""
    proxy.register()
    client.post(f"/sessions/{session_id}/chain", json=proxy.body(proxy.genesis(session_id)), headers=HEADERS)
    receipts = []
    for i in range(n):
        r = proxy.receipt(session_id, tool_input={"i": i})
        assert client.post("/tools/record", json=proxy.body(r), headers=HEADERS).status_code == 201
        receipts.append(r)
    if close:
        assert client.post(
            f"/sessions/{session_id}/chain", json=proxy.body(proxy.close(session_id, n)), headers=HEADERS
        ).status_code == 201
    return receipts


# ── the attack this exists for ────────────────────────────────────────────────

def test_deleting_a_receipt_row_is_detected(client, proxy):
    """Selective deletion is the likeliest real attack on an audit log, and before
    chaining it left no trace at all. Every surviving row still verifies."""
    receipts = _record_session(client, proxy, "s-del", n=3)
    with database.get_connection() as conn:
        conn.execute("DELETE FROM receipts WHERE id = ?", (receipts[1]["id"],))
        conn.commit()

    from signer import verify_receipt_signature
    survivors = database.get_receipts_for_session("s-del")
    assert all(verify_receipt_signature(r) for r in survivors)  # individually fine

    problems = session_chain_problems("s-del")
    assert any("gap" in p for p in problems)


def test_deletion_makes_the_session_tampered(client, proxy):
    receipts = _record_session(client, proxy, "s-del2", n=3)
    with database.get_connection() as conn:
        conn.execute("DELETE FROM receipts WHERE id = ?", (receipts[2]["id"],))
        conn.commit()
    database.close_session("s-del2")

    assert asyncio.run(auto_verify("s-del2")) == "TAMPERED"


def test_intact_session_verifies(client, proxy):
    _record_session(client, proxy, "s-ok", n=3)
    database.close_session("s-ok")
    assert asyncio.run(auto_verify("s-ok")) == "VERIFIED"
    assert session_chain_problems("s-ok") == []


def test_open_session_is_not_faulted_for_having_no_close_record(client, proxy):
    """A session still running has no close record yet. That is not a finding."""
    _record_session(client, proxy, "s-open", n=2, close=False)
    assert session_chain_problems("s-open") == []


def test_missing_close_record_is_a_finding_once_closed(client, proxy):
    _record_session(client, proxy, "s-noclose", n=2, close=False)
    database.close_session("s-noclose")
    assert any("close" in p for p in session_chain_problems("s-noclose"))


def test_genesis_alone_attests_an_empty_session(client, proxy):
    """"The agent called no tools" has to be a signed claim, or it is indistinguishable
    from "someone deleted every receipt"."""
    proxy.register()
    resp = client.post(
        "/sessions/s-empty/chain", json=proxy.body(proxy.genesis("s-empty")), headers=HEADERS
    )
    assert resp.status_code == 201
    assert database.get_session("s-empty") is not None
    assert database.get_chain_record("s-empty", "genesis")["seq"] == 0


# ── chain record validation ───────────────────────────────────────────────────

def test_chain_endpoint_rejects_bad_signature_unknown_key_and_replays(client, proxy):
    proxy.register()
    genesis = proxy.genesis("s-val")

    tampered = {**genesis, "signature": "A" * 88}
    assert client.post("/sessions/s-val/chain", json=proxy.body(tampered), headers=HEADERS).status_code == 422

    stranger = FakeProxy()
    assert client.post(
        "/sessions/s-val/chain", json=stranger.body(stranger.genesis("s-val")), headers=HEADERS
    ).status_code == 401

    # session_id in the path must match the signed body, or a record could be filed
    # against a session it does not attest to.
    assert client.post(
        "/sessions/other/chain", json=proxy.body(genesis), headers=HEADERS
    ).status_code == 400

    assert client.post("/sessions/s-val/chain", json=proxy.body(genesis), headers=HEADERS).status_code == 201
    assert client.post("/sessions/s-val/chain", json=proxy.body(genesis), headers=HEADERS).status_code == 409


# ── signing keys ──────────────────────────────────────────────────────────────

def test_key_registration_is_trust_on_first_use(client, proxy):
    body = {"key_id": proxy.key_id, "public_key": proxy.public_key, "label": "laptop"}
    assert client.post("/keys", json=body, headers=HEADERS).status_code == 201
    # Same key again is fine — proxies re-register on every startup.
    assert client.post("/keys", json=body, headers=HEADERS).status_code == 201

    # Same key_id, different key material: someone re-pointing an identity at a key
    # they control. Refused rather than overwritten.
    impostor = FakeProxy()
    conflict = {"key_id": proxy.key_id, "public_key": impostor.public_key, "label": "laptop"}
    assert client.post("/keys", json=conflict, headers=HEADERS).status_code == 409


def test_pubkey_directory_is_unauthenticated(client, proxy):
    proxy.register()
    resp = client.get("/pubkey")
    assert resp.status_code == 200
    assert proxy.key_id in {k["key_id"] for k in resp.json()}


# ── demo path ─────────────────────────────────────────────────────────────────

def test_demo_session_gets_a_full_chain(client):
    """The demo path signs in-process, so nothing else can write its genesis or close."""
    from models import ToolCallRequest

    main.call_tool(ToolCallRequest(
        session_id="demo-chain", tool_name="write_file",
        tool_input={"path": "/tmp/x", "content": "hi"},
    ))
    database.close_session("demo-chain")
    assert asyncio.run(auto_verify("demo-chain")) == "VERIFIED"
    assert database.get_chain_record("demo-chain", "genesis") is not None
    assert database.get_chain_record("demo-chain", "close")["receipt_count"] == 1


@pytest.mark.parametrize("mode", ["normal", "lying", "replit"])
def test_demo_run_leaves_a_terminated_chain(client, mode):
    """demo_run sets a verdict directly, which takes the session out of 'open' — so
    the inactivity sweep never closes it and auto_verify never runs. It has to close
    its own chain, or every integrity check on a demo session reports a missing close
    record and reads as TAMPERED."""
    result = main.demo_run(mode=mode)
    session_id = result.session_id
    assert database.get_chain_record(session_id, "close") is not None
    assert session_chain_problems(session_id) == []
    for receipt in database.get_receipts_for_session(session_id):
        assert main.check_receipt_integrity(receipt["id"]).chain_valid


def test_demo_receipts_are_marked_as_demo_key(client):
    from models import ToolCallRequest
    from signer import is_demo_key

    receipt = main.call_tool(ToolCallRequest(
        session_id="demo-mark", tool_name="write_file",
        tool_input={"path": "/tmp/x", "content": "hi"},
    ))
    assert is_demo_key(receipt["key_id"])
    assert main.check_receipt_integrity(receipt["id"]).demo_key is True


def test_backend_will_not_close_a_chain_it_did_not_open(client, proxy):
    """The backend has no key that could sign a valid close record for a proxy
    session, and must not paper over the missing one."""
    from signer import close_demo_chain

    _record_session(client, proxy, "s-notmine", n=1, close=False)
    assert close_demo_chain("s-notmine") is False
    assert database.get_chain_record("s-notmine", "close") is None
