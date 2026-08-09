"""Format-level tests for receipts_core: signing, tampering, keys, chain walking.

The vectors test is the important one. It is what stops the canonical serialisation
from drifting silently — a drift that would break every independent verifier written
against docs/RECEIPT_FORMAT.md while every test that only round-trips through this
implementation kept passing.
"""
import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from receipts_core import keys as K
from receipts_core import receipt as R

VECTORS_PATH = Path(__file__).parent / "fixtures" / "vectors.json"


@pytest.fixture(scope="module")
def vectors():
    return json.loads(VECTORS_PATH.read_text())


@pytest.fixture(scope="module")
def vector_key(vectors):
    seed = base64.b64decode(vectors["private_key_seed_b64"])
    private = Ed25519PrivateKey.from_private_bytes(seed)
    return private, private.public_key()


@pytest.fixture
def keypair():
    return K.generate_keypair()


# ── test vectors ──────────────────────────────────────────────────────────────

def test_vector_key_identity(vectors, vector_key):
    _, public = vector_key
    assert K.encode_public(public) == vectors["public_key_b64"]
    assert K.key_id(public) == vectors["key_id"]


def test_vector_canonical_bytes(vectors):
    for example in vectors["canonical_examples"]:
        assert R.canonical(example["input"]).decode() == example["canonical"]


def test_vector_signatures_reproduce_exactly(vectors, vector_key):
    """Ed25519 is deterministic — we must produce the published bytes, not merely
    signatures that happen to verify."""
    private, _ = vector_key

    assert R.sign_chain_record(vectors["genesis"], private) == vectors["genesis"]["signature"]
    assert R.chain_hash(vectors["genesis"]) == vectors["genesis"]["record_hash"]

    for r in vectors["receipts"]:
        assert R.sign_receipt(r, private) == r["signature"]
        assert R.receipt_hash(r) == r["receipt_hash"]

    assert R.sign_chain_record(vectors["close"], private) == vectors["close"]["signature"]
    assert R.chain_hash(vectors["close"]) == vectors["close"]["record_hash"]


def test_vector_records_verify(vectors, vector_key):
    _, public = vector_key
    assert R.verify_chain_record(vectors["genesis"], public)
    assert R.verify_chain_record(vectors["close"], public)
    assert all(R.verify_receipt(r, public) for r in vectors["receipts"])


def test_vector_payload_hashes_match(vectors):
    payloads = vectors["payloads"]
    for r in vectors["receipts"]:
        attached = {**r, **payloads[r["id"]]}
        assert R.verify_content(attached)


def test_vector_chain_is_intact(vectors):
    assert R.verify_chain(vectors["genesis"], vectors["receipts"], vectors["close"]) == []


# ── tampering ─────────────────────────────────────────────────────────────────

def test_flipping_one_byte_of_the_payload_breaks_content_check(vectors):
    r = vectors["receipts"][0]
    payload = vectors["payloads"][r["id"]]
    tampered = {
        **r,
        "tool_input": payload["tool_input"],
        "tool_output": {**payload["tool_output"], "bytes_written": 16},
    }
    assert not R.verify_content(tampered)


@pytest.mark.parametrize(
    "field, value",
    [
        ("tool_name", "db_query"),
        ("output_hash", "0" * 64),
        ("status", "error"),
        ("seq", 99),
        ("prev_hash", "0" * 64),
        ("timestamp", "2030-01-01T00:00:00+00:00"),
        ("session_id", "mcp-somewhere-else"),
        ("key_id", "ffffffffffffffff"),
        ("sig_alg", "hmac-sha256"),
    ],
)
def test_editing_any_signed_field_breaks_the_signature(vectors, vector_key, field, value):
    _, public = vector_key
    tampered = {**vectors["receipts"][0], field: value}
    assert not R.verify_receipt(tampered, public)


def test_receipt_signed_with_key_a_does_not_verify_under_key_b(keypair):
    private_a, _ = keypair
    _, public_b = K.generate_keypair()
    r = R.build_receipt(
        "s1", "write_file", {"path": "/tmp/x"}, {"ok": True}, "success",
        seq=1, prev_hash=R.GENESIS_PREV_HASH, key_id="aaaaaaaaaaaaaaaa",
        private_key=private_a,
    )
    assert R.verify_receipt(r, private_a.public_key())
    assert not R.verify_receipt(r, public_b)


def test_malformed_signature_is_a_failure_not_an_exception(vectors, vector_key):
    _, public = vector_key
    for bad in ("not base64!!", "", "YWJj", None):
        assert not R.verify_receipt({**vectors["receipts"][0], "signature": bad}, public)
    missing = {k: v for k, v in vectors["receipts"][0].items() if k != "signature"}
    assert not R.verify_receipt(missing, public)


# ── chain ─────────────────────────────────────────────────────────────────────

def _session(private, key_id, n):
    genesis = R.build_chain_record("genesis", "s1", 0, R.GENESIS_PREV_HASH, key_id, private)
    receipts = []
    prev = R.chain_hash(genesis)
    for i in range(1, n + 1):
        r = R.build_receipt(
            "s1", "write_file", {"i": i}, {"ok": True}, "success",
            seq=i, prev_hash=prev, key_id=key_id, private_key=private,
        )
        receipts.append(r)
        prev = r["receipt_hash"]
    close = R.build_chain_record(
        "close", "s1", n + 1, prev, key_id, private, receipt_count=n
    )
    return genesis, receipts, close


def test_empty_session_still_chains(keypair):
    private, public = keypair
    genesis, receipts, close = _session(private, K.key_id(public), 0)
    assert receipts == []
    assert R.verify_chain(genesis, receipts, close) == []


def test_deleting_a_middle_receipt_is_detected(keypair):
    private, public = keypair
    genesis, receipts, close = _session(private, K.key_id(public), 3)
    problems = R.verify_chain(genesis, receipts[:1] + receipts[2:], close)
    assert any("gap" in p for p in problems)


def test_truncating_the_tail_is_detected(keypair):
    """The close record is what makes this visible — without it, dropping the last
    receipt leaves a chain that is internally consistent."""
    private, public = keypair
    genesis, receipts, close = _session(private, K.key_id(public), 3)
    problems = R.verify_chain(genesis, receipts[:-1], close)
    assert any("truncated" in p or "receipts" in p for p in problems)


def test_broken_prev_hash_link_is_detected(keypair):
    private, public = keypair
    genesis, receipts, close = _session(private, K.key_id(public), 3)
    receipts[1] = {**receipts[1], "prev_hash": "0" * 64}
    problems = R.verify_chain(genesis, receipts, close)
    assert any("broken link" in p for p in problems)


def test_missing_genesis_and_close_are_reported(keypair):
    private, public = keypair
    _, receipts, _ = _session(private, K.key_id(public), 2)
    problems = R.verify_chain(None, receipts, None)
    assert any("genesis" in p for p in problems)
    assert any("close" in p for p in problems)


def test_duplicate_seq_is_reported(keypair):
    private, public = keypair
    genesis, receipts, close = _session(private, K.key_id(public), 2)
    problems = R.verify_chain(genesis, receipts + [receipts[1]], close)
    assert any("duplicate seq" in p for p in problems)


# ── keys ──────────────────────────────────────────────────────────────────────

def test_load_or_create_persists_and_reloads_the_same_key(tmp_path):
    path = tmp_path / "nested" / "signing_key.pem"
    private1, kid1 = K.load_or_create(path)
    private2, kid2 = K.load_or_create(path)
    assert kid1 == kid2
    assert K.encode_public(private1.public_key()) == K.encode_public(private2.public_key())


def test_created_key_file_is_not_readable_by_others(tmp_path):
    path = tmp_path / "signing_key.pem"
    K.load_or_create(path)
    assert path.stat().st_mode & 0o077 == 0


def test_public_key_encoding_round_trips(keypair):
    _, public = keypair
    assert K.encode_public(K.decode_public(K.encode_public(public))) == K.encode_public(public)
