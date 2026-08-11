"""Backend-side receipt verification, and the one signing key the backend still holds.

The backend does not sign production receipts. The MCP proxy does, on the agent's host,
with a private key this process never sees — so the operator running this backend cannot
fabricate or rewrite a receipt and have it verify. That property is the whole product.

What remains here:

  * verification against the public keys registered in the ``signing_keys`` table;
  * a demo keypair, used only by ``/tools/call`` and ``/demo/run``, which execute mock
    tools in this process and therefore have no proxy to sign for them. It is labelled
    as a demo key everywhere it surfaces, because a receipt signed by the party storing
    it is exactly the thing this design exists to stop being mistaken for evidence.
"""
import sys
from pathlib import Path

# receipts_core lives at the repo root, while the backend runs with backend/ as its
# working directory (both locally and in the container). Tests do the same for backend
# modules. One line here beats restructuring every flat import in this package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from receipts_core import keys as _keys                      # noqa: E402
from receipts_core.receipt import (                          # noqa: E402
    GENESIS_PREV_HASH,
    SCHEMA_VERSION,
    SIG_ALG,
    build_chain_record,
    build_receipt,
    chain_hash,
    hash_dict,
    receipt_hash,
    verify_chain,
    verify_content as verify_receipt_content,
    verify_chain_record as _verify_chain_record,
    verify_receipt as _verify_receipt,
)

from database import (                                       # noqa: E402
    get_chain_head,
    get_chain_record,
    get_receipts_for_session,
    get_signing_key,
    insert_chain_record,
    register_signing_key,
)
from settings import get_settings                            # noqa: E402

DEMO_KEY_LABEL = "DEMO KEY — signed by the backend, not evidence"

_demo_key = None
_demo_key_id = None


def compute_claimed_hash(output: dict) -> str:
    return hash_dict(output)


# ── verification ──────────────────────────────────────────────────────────────

def _public_key_for(key_id: str):
    row = get_signing_key(key_id)
    if row is None:
        return None
    try:
        return _keys.decode_public(row["public_key"])
    except (ValueError, TypeError):
        return None


def verify_receipt_signature(receipt: dict) -> bool:
    """Whether a stored receipt verifies under the registered key it names.

    An unregistered key_id is a verification failure, not an error: a receipt we cannot
    attribute to a known signer is not a receipt we can vouch for.
    """
    public_key = _public_key_for(receipt.get("key_id", ""))
    return public_key is not None and _verify_receipt(receipt, public_key)


def verify_chain_record_signature(record: dict) -> bool:
    public_key = _public_key_for(record.get("key_id", ""))
    return public_key is not None and _verify_chain_record(record, public_key)


# ── demo signing ──────────────────────────────────────────────────────────────

def demo_key():
    """Load-or-create the demo keypair and make sure it is registered.

    Lazy rather than at import so a production backend with ENABLE_DEMO_TOOLS=false
    never creates a signing key file at all.
    """
    global _demo_key, _demo_key_id
    if _demo_key is None:
        _demo_key, _demo_key_id = _keys.load_or_create(
            get_settings().resolved_demo_key_path
        )
    # Re-registered on every call, not just on load. Registration is idempotent, and
    # the cached key must be present in whatever database this process is pointed at
    # now — which is not necessarily the one it was pointed at when the key loaded.
    register_signing_key(
        _demo_key_id, _keys.encode_public(_demo_key.public_key()), DEMO_KEY_LABEL
    )
    return _demo_key, _demo_key_id


def is_demo_key(key_id: str) -> bool:
    row = get_signing_key(key_id)
    return row is not None and row["label"] == DEMO_KEY_LABEL


def close_demo_chain(session_id: str) -> bool:
    """Write the close record for a demo-signed session. Returns whether it wrote one.

    Only for sessions whose genesis this backend signed. A proxy-signed session must
    close itself: the backend has no key that could produce a valid close record for
    it, and a session left without one is correctly reported as unterminated rather
    than quietly papered over.
    """
    genesis = get_chain_record(session_id, "genesis")
    if genesis is None or not is_demo_key(genesis["key_id"]):
        return False
    if get_chain_record(session_id, "close") is not None:
        return False

    private_key, key_id = demo_key()
    last_seq, prev_hash = get_chain_head(session_id)
    close = build_chain_record(
        "close", session_id, last_seq + 1, prev_hash, key_id, private_key,
        receipt_count=len(get_receipts_for_session(session_id)),
    )
    insert_chain_record(close)
    return True
