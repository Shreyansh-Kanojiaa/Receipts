"""Shared receipt format: canonical serialisation, Ed25519 signing, hash chaining.

Deliberately dependency-light (``cryptography`` only) because three separate things
import it: the backend (which must not pull in the MCP SDK), the MCP proxy (which must
not pull in FastAPI), and the standalone offline verifier (which must pull in as close
to nothing as possible).

The format itself is specified in ``docs/RECEIPT_FORMAT.md``. That document is the
contract; this module is one implementation of it.
"""
from .receipt import (  # noqa: F401
    GENESIS_PREV_HASH,
    SCHEMA_VERSION,
    SIG_ALG,
    build_chain_record,
    build_receipt,
    canonical,
    chain_hash,
    hash_dict,
    receipt_hash,
    sign_chain_record,
    sign_receipt,
    verify_chain,
    verify_chain_record,
    verify_content,
    verify_receipt,
)
from .keys import (  # noqa: F401
    decode_public,
    encode_public,
    generate_keypair,
    key_id,
    load_or_create,
)
