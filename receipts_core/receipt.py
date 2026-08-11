"""The receipt format: canonical bytes, Ed25519 signatures, per-session hash chain.

Everything here exists so that a third party who has never run this code can verify a
receipt from ``docs/RECEIPT_FORMAT.md`` alone. Two rules follow from that:

  1. The canonical serialisation is frozen. An independent verifier in another language
     must reproduce these bytes exactly, so nothing about ``canonical()`` may change
     without a ``SCHEMA_VERSION`` bump and new test vectors.
  2. ``key_id`` and ``sig_alg`` sit *inside* the signed region. Outside it, an attacker
     could re-point a valid signature at a different key or downgrade the algorithm and
     the signature would still check out.
"""
import base64
import hashlib
import json
import uuid
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

SCHEMA_VERSION = 2
SIG_ALG = "ed25519"

# The chain's anchor. Genesis is seq 0 and points at nothing.
GENESIS_PREV_HASH = "0" * 64

# Field order here is irrelevant to the bytes (canonical() sorts keys) but the *set* is
# load-bearing: adding or removing a field changes every signature.
RECEIPT_SIGNED_FIELDS = (
    "schema_version",
    "id",
    "session_id",
    "seq",
    "prev_hash",
    "tool_name",
    "timestamp",
    "input_hash",
    "output_hash",
    "status",
    "key_id",
    "sig_alg",
)

# Genesis and close records share one field set — genesis simply carries
# receipt_count 0. One shape beats two nearly-identical ones.
CHAIN_SIGNED_FIELDS = (
    "schema_version",
    "kind",
    "session_id",
    "seq",
    "prev_hash",
    "timestamp",
    "receipt_count",
    "key_id",
    "sig_alg",
)


# ── canonical bytes ───────────────────────────────────────────────────────────

def canonical(obj: dict) -> bytes:
    """The one true serialisation: sorted keys, no whitespace, UTF-8.

    Unchanged from the original HMAC implementation, deliberately — it was already
    correct and receipts signed by any implementation must agree byte for byte.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def hash_dict(obj: dict) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def _signed_view(record: dict, fields: tuple[str, ...]) -> dict:
    """Project a record down to its signed region.

    Missing fields raise KeyError rather than defaulting: a record that cannot be
    projected is not a record, and silently signing a partial view would produce a
    signature that verifies over less than the reader assumes.
    """
    return {k: record[k] for k in fields}


def _record_hash(record: dict, fields: tuple[str, ...]) -> str:
    return hashlib.sha256(canonical(_signed_view(record, fields))).hexdigest()


def receipt_hash(receipt: dict) -> str:
    """Hash of a receipt's signed region — what the next receipt's prev_hash points at."""
    return _record_hash(receipt, RECEIPT_SIGNED_FIELDS)


def chain_hash(record: dict) -> str:
    """Hash of a genesis/close record's signed region."""
    return _record_hash(record, CHAIN_SIGNED_FIELDS)


# ── signing ───────────────────────────────────────────────────────────────────

def _sign(record: dict, fields: tuple[str, ...], private_key: Ed25519PrivateKey) -> str:
    return base64.b64encode(
        private_key.sign(canonical(_signed_view(record, fields)))
    ).decode("ascii")


def _verify(record: dict, fields: tuple[str, ...], public_key: Ed25519PublicKey) -> bool:
    """Return whether the record's signature is valid under this key.

    Any malformed input (missing field, non-base64 signature, wrong-length signature)
    is a verification failure, not an exception to handle at every call site.
    """
    try:
        signature = base64.b64decode(record["signature"], validate=True)
        public_key.verify(signature, canonical(_signed_view(record, fields)))
        return True
    except (InvalidSignature, KeyError, TypeError, ValueError):
        # binascii.Error (bad base64) subclasses ValueError, so it is covered here.
        return False


def sign_receipt(receipt: dict, private_key: Ed25519PrivateKey) -> str:
    return _sign(receipt, RECEIPT_SIGNED_FIELDS, private_key)


def verify_receipt(receipt: dict, public_key: Ed25519PublicKey) -> bool:
    return _verify(receipt, RECEIPT_SIGNED_FIELDS, public_key)


def sign_chain_record(record: dict, private_key: Ed25519PrivateKey) -> str:
    return _sign(record, CHAIN_SIGNED_FIELDS, private_key)


def verify_chain_record(record: dict, public_key: Ed25519PublicKey) -> bool:
    return _verify(record, CHAIN_SIGNED_FIELDS, public_key)


def verify_content(receipt: dict) -> bool:
    """Whether the raw tool_input/tool_output still hash to the signed hash fields.

    The signature covers the hash fields, not the raw payloads, so editing a stored
    payload while leaving input_hash/output_hash alone passes signature verification.
    This catches that.

    A receipt with no payloads attached (they are optional in an export) has nothing to
    check — that is "unknown", not "tampered", so it passes.
    """
    if receipt.get("tool_input") is None or receipt.get("tool_output") is None:
        return True
    return (
        hash_dict(receipt["tool_input"]) == receipt["input_hash"]
        and hash_dict(receipt["tool_output"]) == receipt["output_hash"]
    )


# ── construction ──────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_receipt(
    session_id: str,
    tool_name: str,
    tool_input: dict,
    tool_output: dict,
    status: str,
    seq: int,
    prev_hash: str,
    key_id: str,
    private_key: Ed25519PrivateKey,
    timestamp: str | None = None,
    receipt_id: str | None = None,
) -> dict:
    """Build and sign one receipt. Returns the full record including receipt_hash.

    ``timestamp`` and ``receipt_id`` are injectable so test vectors are reproducible;
    callers in production leave them alone.
    """
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "id": receipt_id or str(uuid.uuid4()),
        "session_id": session_id,
        "seq": seq,
        "prev_hash": prev_hash,
        "tool_name": tool_name,
        "timestamp": timestamp or _now(),
        "input_hash": hash_dict(tool_input),
        "output_hash": hash_dict(tool_output),
        "status": status,
        "key_id": key_id,
        "sig_alg": SIG_ALG,
    }
    receipt["signature"] = sign_receipt(receipt, private_key)
    receipt["receipt_hash"] = receipt_hash(receipt)
    return receipt


def build_chain_record(
    kind: str,
    session_id: str,
    seq: int,
    prev_hash: str,
    key_id: str,
    private_key: Ed25519PrivateKey,
    receipt_count: int = 0,
    timestamp: str | None = None,
) -> dict:
    """Build and sign a 'genesis' or 'close' record.

    Genesis exists so that a session with zero tool calls is still attested — otherwise
    "the agent called nothing" and "someone deleted every receipt" look identical.
    Close pins the final seq and prev_hash, so truncating the chain is detectable too.
    """
    if kind not in ("genesis", "close"):
        raise ValueError(f"unknown chain record kind: {kind}")
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "session_id": session_id,
        "seq": seq,
        "prev_hash": prev_hash,
        "timestamp": timestamp or _now(),
        "receipt_count": receipt_count,
        "key_id": key_id,
        "sig_alg": SIG_ALG,
    }
    record["signature"] = sign_chain_record(record, private_key)
    record["record_hash"] = chain_hash(record)
    return record


# ── chain verification ────────────────────────────────────────────────────────

def verify_chain(
    genesis: dict | None,
    receipts: list[dict],
    close: dict | None,
    require_close: bool = True,
) -> list[str]:
    """Walk a session's chain structurally. Returns problems; empty means intact.

    Structure only — signatures are checked separately, because the backend already
    verifies each receipt's signature on write and the offline verifier wants to report
    signature failures and chain failures as distinct findings.

    This is the function that makes a deleted row visible: a missing seq leaves a gap,
    and the surviving receipt's prev_hash no longer matches its predecessor.

    ``require_close=False`` is for a session still in progress, where no close record
    exists yet and its absence is not a finding. An exported bundle always requires
    one — without it the tail of the chain could have been trimmed unnoticed.
    """
    problems: list[str] = []
    ordered = sorted(receipts, key=lambda r: r["seq"])

    if genesis is None:
        problems.append("missing genesis record")
    else:
        if genesis.get("seq") != 0:
            problems.append(f"genesis has seq {genesis.get('seq')}, expected 0")
        if genesis.get("prev_hash") != GENESIS_PREV_HASH:
            problems.append("genesis prev_hash is not the all-zero anchor")

    seen: set[int] = set()
    for r in ordered:
        if r["seq"] in seen:
            problems.append(f"duplicate seq {r['seq']}")
        seen.add(r["seq"])

    expected_seq = 1
    prev = chain_hash(genesis) if genesis is not None else None
    for r in ordered:
        if r["seq"] != expected_seq:
            detail = (
                f"— {r['seq'] - expected_seq} receipt(s) missing"
                if r["seq"] > expected_seq
                else "— sequence runs backwards"
            )
            problems.append(
                f"chain gap: expected seq {expected_seq}, found {r['seq']} "
                f"(receipt {r.get('id')}) {detail}"
            )
            expected_seq = r["seq"]
            prev = None  # the link across a gap is unknowable, don't report it twice
        if prev is not None and r.get("prev_hash") != prev:
            problems.append(
                f"broken link at seq {r['seq']} (receipt {r.get('id')}): "
                "prev_hash does not match the preceding record"
            )
        prev = receipt_hash(r)
        expected_seq += 1

    if close is None:
        if require_close:
            problems.append("missing session close record")
        return problems

    if close.get("seq") != expected_seq:
        problems.append(
            f"close record has seq {close.get('seq')}, expected {expected_seq} — "
            "the chain was truncated"
        )
    if close.get("receipt_count") != len(ordered):
        problems.append(
            f"close record claims {close.get('receipt_count')} receipts, "
            f"{len(ordered)} present"
        )
    final = prev if prev is not None else (
        chain_hash(genesis) if genesis is not None else None
    )
    if final is not None and close.get("prev_hash") != final:
        problems.append("close record prev_hash does not match the final receipt")

    return problems
