"""Auto-verification: checks the cryptographic integrity of a closed session.

Two independent checks:

  * per receipt — the Ed25519 signature verifies under its registered key, and the
    stored payloads still hash to the signed hash fields;
  * per session — the hash chain is unbroken, which is the only way a *deleted* row
    becomes visible. Every surviving receipt of a tampered-with session still verifies
    individually; it is the missing seq and the broken prev_hash link that show it.

This detects TAMPERED or VERIFIED. It cannot detect CONTRADICTED or UNVERIFIED because
those require the agent's original claimed output, which only manual reconciliation has.
"""
from datetime import datetime, timezone

from database import (
    get_receipts_for_session,
    get_session,
    update_session_verdict,
    update_session_status,
    update_receipt_verdict,
)
from signer import close_demo_chain, verify_receipt_signature, verify_receipt_content
from verifier import session_chain_problems
from logging_config import get_logger
from alerts import fire_alerts

logger = get_logger("receipts.verify")


async def auto_verify(session_id: str) -> str | None:
    """Check signatures and the hash chain for a session.

    Returns 'TAMPERED', 'VERIFIED', or None (no receipts — scope unknown).
    """
    t0 = datetime.now(timezone.utc)

    # Demo sessions have no proxy to write their close record, and a session missing
    # one is reported as truncated. Done here rather than at each close call site
    # because every path into a closed session — the explicit endpoint and the
    # inactivity sweep — arrives at auto_verify.
    close_demo_chain(session_id)

    # Don't overwrite a full-claim verdict set by demo_run or manual reconciliation.
    existing = get_session(session_id)
    if existing and existing.get("verification_scope") == "full_claim":
        logger.info(
            "auto_verify skipped: full_claim verdict already set",
            extra={"session_id": session_id},
        )
        return existing.get("auto_verdict")

    receipts = get_receipts_for_session(session_id)

    if not receipts:
        # Session exists but no tools were called — we know nothing.
        # Don't write a verdict; just mark it closed.
        update_session_status(session_id, "closed")
        logger.info(
            "auto_verify: no receipts, verdict deferred to manual reconciliation",
            extra={"session_id": session_id},
        )
        return None

    tampered = [
        r for r in receipts
        if not verify_receipt_signature(r) or not verify_receipt_content(r)
    ]

    # Record the per-receipt verdict for tampered rows so the ledger and the
    # tamper_alerts stat reflect tampering caught on this signature-only path.
    # Intact receipts are left unmarked: a valid signature does not prove the
    # agent's *claim* was correct, so we don't write 'VERIFIED' here.
    for r in tampered:
        update_receipt_verdict(r["id"], "TAMPERED")
        await fire_alerts("TAMPERED", session_id, r)

    chain_problems = session_chain_problems(session_id)
    if chain_problems:
        logger.warning(
            "session chain is damaged",
            extra={"session_id": session_id, "chain_problems": chain_problems},
        )
        # No per-receipt verdict: a gap is damage to the session, and blaming the
        # receipts that survived would point the ledger at the wrong rows.
        await fire_alerts("TAMPERED", session_id, receipts[0])

    verdict = "TAMPERED" if (tampered or chain_problems) else "VERIFIED"
    now = datetime.now(timezone.utc).isoformat()
    update_session_verdict(session_id, verdict, now, scope="signature_only")

    duration_ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
    logger.info(
        "auto_verify complete (signature-only)",
        extra={
            "session_id": session_id,
            "verdict": verdict,
            "scope": "signature_only",
            "receipt_count": len(receipts),
            "chain_problems": len(chain_problems),
            "duration_ms": duration_ms,
        },
    )

    return verdict
