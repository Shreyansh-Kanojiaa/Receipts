import asyncio
import csv
import io
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

import sqlite3

from models import (
    AlertDeliveryResponse,
    AlertRuleCreate,
    AlertRuleResponse,
    AlertRuleUpdate,
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyResponse,
    ChainRecordRequest,
    ClaimedOutput,
    CloseSessionResponse,
    DemoRunResponse,
    ReceiptIntegrityResponse,
    ReceiptResponse,
    RevokeApiKeyResponse,
    SessionResponse,
    SigningKeyCreate,
    SigningKeyResponse,
    ToolCallRequest,
    ToolRecordRequest,
    ToolStatsResponse,
    VerifyRequest,
    VerifyResponse,
    WhoamiResponse,
)
from database import (
    create_alert_rule,
    get_alert_deliveries,
    delete_alert_rule,
    get_alert_rule,
    get_alert_rules,
    get_chain_head,
    get_chain_record,
    get_signing_key,
    init_db,
    insert_chain_record,
    insert_receipt,
    list_signing_keys,
    register_signing_key,
    get_receipt,
    get_receipts_for_session,
    get_receipt_for_session,
    get_all_receipts,
    get_stats,
    get_tool_stats,
    get_all_sessions,
    get_session,
    list_api_keys,
    revoke_api_key,
    update_alert_rule,
    upsert_session,
    create_empty_session,
    close_session,
    get_open_sessions_older_than,
    update_session_verdict,
)
from tools import execute_tool, TOOL_REGISTRY
from signer import (
    GENESIS_PREV_HASH,
    SCHEMA_VERSION,
    SIG_ALG,
    build_chain_record,
    build_receipt,
    chain_hash,
    close_demo_chain,
    demo_key,
    hash_dict,
    is_demo_key,
    receipt_hash,
    verify_chain,
    verify_chain_record_signature,
    verify_receipt_signature,
    verify_receipt_content,
)
from verifier import run_verify, derive_verdict, session_chain_problems
from auto_verify import auto_verify
from alerts import fire_alerts, build_alert_payload
from auth import require_viewer, require_proxy, require_admin, seed_api_keys, create_api_key
from settings import get_settings
from logging_config import configure_logging, get_logger

settings = get_settings()
configure_logging(level=settings.log_level, json_output=settings.log_json)
logger = get_logger("receipts.api")


async def timeout_checker_loop() -> None:
    while True:
        await asyncio.sleep(settings.checker_interval_seconds)
        try:
            stale = get_open_sessions_older_than(settings.inactivity_timeout_seconds)
        except Exception:
            logger.exception("timeout checker error")
            continue

        for session in stale:
            sid = session["session_id"]
            # Per session: one session that fails to close or verify (a bad row, an
            # alert delivery blowing up) must not strand the rest of the sweep.
            try:
                row = close_session(sid)
                count = row["receipt_count"] if row else None
                logger.info(
                    "session closed (timeout)",
                    extra={"session_id": sid, "receipt_count": count},
                )
                await auto_verify(sid)
            except Exception:
                logger.exception("timeout sweep failed for session", extra={"session_id": sid})


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    seed_api_keys()
    if settings.enable_demo_tools:
        _, demo_key_id = demo_key()
        # Loud on purpose: receipts signed here are signed by the party storing them,
        # which is precisely the arrangement the Ed25519/proxy split exists to end.
        logger.warning(
            "demo tools are enabled — /tools/call and /demo/run sign with a backend-held "
            "demo key and their receipts are NOT evidence",
            extra={"key_id": demo_key_id, "environment": settings.environment},
        )
    logger.info("receipts backend started", extra={"environment": settings.environment})
    task = asyncio.create_task(timeout_checker_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="Receipts", version="0.1.0", lifespan=lifespan)

# Rate limiting: a global per-client-IP default applied via middleware (no per-route
# decorators, so route signatures stay clean and unit-callable).
limiter = Limiter(key_func=get_remote_address, default_limits=[settings.rate_limit])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── health ─────────────────────────────────────────────────────────────────────

@app.get("/healthz")
def healthz():
    """Liveness: the process is up. Always 200, no auth."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Readiness: dependencies (DB) are reachable. No auth."""
    try:
        get_stats()
    except Exception:
        raise HTTPException(status_code=503, detail="database unavailable")
    return {"status": "ready"}


# ── demo receipt signing ───────────────────────────────────────────────────────

def _demo_genesis(session_id: str) -> tuple[int, str]:
    """Return the session's chain head, signing a genesis record if it has none.

    Genesis is what makes "the agent called no tools" a claim someone attested to,
    rather than indistinguishable from "every receipt was deleted".
    """
    head = get_chain_head(session_id)
    if head is not None:
        return head
    private_key, key_id = demo_key()
    genesis = build_chain_record(
        "genesis", session_id, 0, GENESIS_PREV_HASH, key_id, private_key
    )
    insert_chain_record(genesis)
    return 0, genesis["record_hash"]


def _persist_receipt(
    session_id: str,
    tool_name: str,
    tool_input: dict,
    tool_output: dict,
    status: str,
) -> dict:
    """Sign and store a receipt with the backend's demo key. DEMO PATH ONLY.

    Real receipts arrive at /tools/record already signed by the proxy and never come
    through here. This exists so a fresh checkout still demonstrates the full chain
    without an MCP proxy running — the mock tools execute in this process, so nothing
    else is in a position to sign for them.
    """
    private_key, key_id = demo_key()
    last_seq, prev_hash = _demo_genesis(session_id)

    receipt = build_receipt(
        session_id=session_id,
        tool_name=tool_name,
        tool_input=tool_input,
        tool_output=tool_output,
        status=status,
        seq=last_seq + 1,
        prev_hash=prev_hash,
        key_id=key_id,
        private_key=private_key,
    )
    receipt["tool_input"]  = tool_input
    receipt["tool_output"] = tool_output
    insert_receipt(receipt)

    is_new = upsert_session(session_id)
    if is_new:
        logger.info("session opened", extra={"session_id": session_id})
    logger.info(
        "receipt recorded (demo key)",
        extra={"session_id": session_id, "tool_name": tool_name, "status": status},
    )
    return receipt


# ── tool calls ────────────────────────────────────────────────────────────────

@app.post("/tools/record", response_model=ReceiptResponse, status_code=201)
def record_tool(req: ToolRecordRequest, _auth: dict = Depends(require_proxy)):
    """Store an already-executed, already-signed tool call (the MCP proxy path).

    This endpoint stores; it does not sign. The proxy signed the receipt on the agent's
    host with a key this process has never held, which is what lets an auditor believe
    the record without having to trust whoever runs this backend.

    Chain continuity is deliberately NOT enforced here. Rejecting a non-contiguous seq
    would make the store the authority on the chain — the exact role this design takes
    away from it — and would also drop receipts a proxy is replaying from its spool
    after an outage. A gap is a finding for the verifier, not a write error.
    """
    receipt = req.model_dump()
    payloads = {"tool_input": receipt["tool_input"], "tool_output": receipt["tool_output"]}

    if receipt["schema_version"] != SCHEMA_VERSION:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported schema_version {receipt['schema_version']}, expected {SCHEMA_VERSION}",
        )
    if receipt["sig_alg"] != SIG_ALG:
        raise HTTPException(status_code=400, detail=f"Unsupported sig_alg: {receipt['sig_alg']}")

    # Before touching signatures: the payloads must be the ones that were signed for.
    # Without this a valid receipt could be stored against unrelated input/output.
    if (
        hash_dict(payloads["tool_input"]) != receipt["input_hash"]
        or hash_dict(payloads["tool_output"]) != receipt["output_hash"]
    ):
        raise HTTPException(
            status_code=422, detail="tool_input/tool_output do not hash to the signed values"
        )

    if get_signing_key(receipt["key_id"]) is None:
        raise HTTPException(
            status_code=401,
            detail=f"Unknown signing key: {receipt['key_id']} — register it via POST /keys",
        )
    if not verify_receipt_signature(receipt):
        logger.warning(
            "rejected receipt with invalid signature",
            extra={"session_id": receipt["session_id"], "key_id": receipt["key_id"]},
        )
        raise HTTPException(status_code=422, detail="Signature does not verify under key_id")

    receipt["receipt_hash"] = receipt_hash(receipt)
    try:
        insert_receipt(receipt)
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail=f"Receipt already stored for session {receipt['session_id']} seq {receipt['seq']}",
        )

    is_new = upsert_session(receipt["session_id"])
    if is_new:
        logger.info("session opened", extra={"session_id": receipt["session_id"]})
    logger.info(
        "receipt recorded",
        extra={
            "session_id": receipt["session_id"], "tool_name": receipt["tool_name"],
            "status": receipt["status"], "seq": receipt["seq"], "key_id": receipt["key_id"],
        },
    )
    return receipt


@app.post("/sessions/{session_id}/chain", status_code=201)
def record_chain(session_id: str, req: ChainRecordRequest, _auth: dict = Depends(require_proxy)):
    """Store a signed genesis or close record for a session.

    Genesis makes an empty session attestable — without it, "the agent called no tools"
    and "someone deleted every receipt" look identical. Close pins the final seq and
    count so truncating the tail of a chain is detectable.
    """
    record = req.model_dump()
    if record["session_id"] != session_id:
        raise HTTPException(status_code=400, detail="session_id in body does not match the path")
    if record["schema_version"] != SCHEMA_VERSION:
        raise HTTPException(status_code=400, detail="Unsupported schema_version")
    if get_signing_key(record["key_id"]) is None:
        raise HTTPException(status_code=401, detail=f"Unknown signing key: {record['key_id']}")
    if not verify_chain_record_signature(record):
        raise HTTPException(status_code=422, detail="Signature does not verify under key_id")

    record["record_hash"] = chain_hash(record)
    try:
        insert_chain_record(record)
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409, detail=f"{record['kind']} record already stored for {session_id}"
        )
    if record["kind"] == "genesis":
        create_empty_session(session_id)
    logger.info(
        "chain record stored",
        extra={"session_id": session_id, "kind": record["kind"], "seq": record["seq"]},
    )
    return record


@app.post("/tools/call", response_model=ReceiptResponse, status_code=201)
def call_tool(req: ToolCallRequest, _auth: dict = Depends(require_proxy)):
    """Execute a built-in mock tool and receipt it (demo only).

    Disabled in production unless ENABLE_DEMO_TOOLS=true. Real deployments use the
    MCP proxy + /tools/record instead.
    """
    if not settings.enable_demo_tools:
        raise HTTPException(status_code=404, detail="Demo tools are disabled")
    if req.tool_name not in TOOL_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {req.tool_name}")

    try:
        output = execute_tool(req.tool_name, req.tool_input)
        status = "success"
    except TypeError as e:
        raise HTTPException(status_code=422, detail=f"Invalid tool input: {e}")
    except Exception as e:
        output = {"error": str(e)}
        status = "error"

    return _persist_receipt(
        session_id=req.session_id,
        tool_name=req.tool_name,
        tool_input=req.tool_input,
        tool_output=output,
        status=status,
    )


# SQLite reads a negative LIMIT as "no limit", so an unclamped ?limit=-1 would
# dump the whole table in one response. Bound every paginated list endpoint.
_Limit = Annotated[int, Query(ge=1, le=1000)]


# ── receipts ──────────────────────────────────────────────────────────────────

@app.get("/receipts/all", response_model=list[ReceiptResponse])
def list_all_receipts(limit: _Limit = 50, _auth: dict = Depends(require_viewer)):
    return get_all_receipts(limit)


_EXPORT_COLUMNS = [
    "id", "session_id", "seq", "prev_hash", "tool_name", "timestamp",
    "input_hash", "output_hash", "status", "verdict", "key_id", "sig_alg", "signature",
]


@app.get("/receipts/export")
def export_receipts(
    format: str = "csv",
    session_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 1000,
    _auth: dict = Depends(require_viewer),
):
    """Export the ledger for offline audit. Hash/signature columns only — the raw
    tool_input/tool_output stay out of the file so an export can be shared without
    leaking payloads."""
    if format not in ("csv", "json"):
        raise HTTPException(status_code=400, detail=f"Unknown format: {format}")

    receipts = (
        get_receipts_for_session(session_id) if session_id else get_all_receipts(limit)
    )
    rows = [{col: r.get(col) for col in _EXPORT_COLUMNS} for r in receipts]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    disposition = f'attachment; filename="receipts-{stamp}.{format}"'

    if format == "json":
        return JSONResponse(rows, headers={"Content-Disposition": disposition})

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_EXPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": disposition},
    )


@app.get("/receipts/{receipt_id}/integrity", response_model=ReceiptIntegrityResponse)
def check_receipt_integrity(receipt_id: str, _auth: dict = Depends(require_viewer)):
    """Re-check one stored receipt against its signature, payload hashes, and chain.

    Read-only: it never writes a verdict, because integrity is not a claim verdict —
    an INTACT receipt can still belong to a CONTRADICTED session.

    The chain check is what makes deletion visible: a receipt can be perfectly signed
    and still sit in a session someone has removed a row from.
    """
    receipt = get_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"Receipt not found: {receipt_id}")

    signature_valid = verify_receipt_signature(receipt)
    content_valid   = verify_receipt_content(receipt)
    chain_problems  = session_chain_problems(receipt["session_id"])
    return ReceiptIntegrityResponse(
        receipt_id=receipt["id"],
        session_id=receipt["session_id"],
        tool_name=receipt["tool_name"],
        signature_valid=signature_valid,
        content_valid=content_valid,
        chain_valid=not chain_problems,
        chain_problems=chain_problems,
        key_id=receipt["key_id"],
        demo_key=is_demo_key(receipt["key_id"]),
        integrity=(
            "INTACT"
            if (signature_valid and content_valid and not chain_problems)
            else "TAMPERED"
        ),
    )


@app.get("/receipts/{session_id}", response_model=list[ReceiptResponse])
def list_receipts(session_id: str, _auth: dict = Depends(require_viewer)):
    return get_receipts_for_session(session_id)


# ── verify ────────────────────────────────────────────────────────────────────

@app.post("/verify", response_model=VerifyResponse)
def verify(req: VerifyRequest, background_tasks: BackgroundTasks = None, _auth: dict = Depends(require_proxy)):
    verdicts = run_verify(req.session_id, req.claimed_outputs)
    if background_tasks:
        for v_obj in verdicts:
            r_verdict = _verdict_str(v_obj)
            if r_verdict != "VERIFIED":
                receipt = _receipt_for_alert(v_obj.receipt_id, req.session_id, v_obj.tool_name, v_obj)
                background_tasks.add_task(fire_alerts, r_verdict, req.session_id, receipt)
    return VerifyResponse(session_id=req.session_id, verdicts=verdicts)


# ── sessions ──────────────────────────────────────────────────────────────────

@app.get("/sessions", response_model=list[SessionResponse])
def list_sessions(limit: _Limit = 50, _auth: dict = Depends(require_viewer)):
    return get_all_sessions(limit)


@app.post("/sessions/{session_id}")
def create_session_endpoint(session_id: str, _auth: dict = Depends(require_proxy)):
    """Create an empty session with no receipts. Used by agents that may not call any tools."""
    created = create_empty_session(session_id)
    return {"session_id": session_id, "created": created}


@app.get("/sessions/{session_id}", response_model=SessionResponse)
def get_session_detail(session_id: str, _auth: dict = Depends(require_viewer)):
    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    return session


@app.post("/sessions/{session_id}/close", response_model=CloseSessionResponse)
async def close_session_endpoint(
    session_id: str,
    background_tasks: BackgroundTasks,
    _auth: dict = Depends(require_proxy),
):
    row = close_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    count = row["receipt_count"]
    logger.info(
        "session closed (explicit)",
        extra={"session_id": session_id, "receipt_count": count},
    )
    background_tasks.add_task(auto_verify, session_id)
    return CloseSessionResponse(
        session_id=session_id,
        status="closed",
        receipt_count=count,
        auto_verify_scheduled=True,
    )


@app.post("/sessions/{session_id}/verify-claim")
def verify_claim(
    session_id: str,
    req: VerifyRequest,
    background_tasks: BackgroundTasks,
    force: bool = False,
    _auth: dict = Depends(require_proxy),
):
    """Full-claim reconciliation: verify agent claimed_outputs against stored receipts.

    Updates the session verdict with scope='full_claim' so the frontend can distinguish
    this from a signature-only auto-verify result.

    Guard: if the session already carries a full_claim verdict, re-running here would
    re-verify the stored receipts against themselves (the caller has no copy of the
    original agent claim), which always collapses to VERIFIED — silently destroying a
    CONTRADICTED verdict from demo_run. So unless ?force=true is passed, return the
    verdict already on record and let the caller decide whether to force a re-run.
    """
    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")

    if not force and session.get("verification_scope") == "full_claim" and session.get("auto_verdict"):
        return {
            "already_verified": True,
            "verdict": session["auto_verdict"],
            "verification_scope": "full_claim",
            "message": "Session already has full claim verification on record",
        }

    verdicts = run_verify(session_id, req.claimed_outputs)
    verdict  = derive_verdict(verdicts)

    # A full claim is supposed to be the agent's complete report. Receipts the
    # ledger holds but the claim never mentions are hidden tool calls — the claim
    # is wrong by omission even when every claim it *does* make checks out.
    claimed_ids = {c.receipt_id for c in req.claimed_outputs}
    unclaimed = [r["id"] for r in get_receipts_for_session(session_id) if r["id"] not in claimed_ids]
    if unclaimed and verdict == "VERIFIED":
        verdict = "CONTRADICTED"
        logger.warning(
            "claim omits recorded receipts",
            extra={"session_id": session_id, "unclaimed_count": len(unclaimed)},
        )

    now = datetime.now(timezone.utc).isoformat()
    verdicts_json = json.dumps([v.model_dump() for v in verdicts])
    update_session_verdict(session_id, verdict, now, scope="full_claim", verdicts_json=verdicts_json)

    for v_obj in verdicts:
        r_verdict = _verdict_str(v_obj)
        if r_verdict != "VERIFIED":
            receipt = _receipt_for_alert(v_obj.receipt_id, session_id, v_obj.tool_name, v_obj)
            background_tasks.add_task(fire_alerts, r_verdict, session_id, receipt)

    return VerifyResponse(
        session_id=session_id, verdicts=verdicts, unclaimed_receipt_ids=unclaimed
    )


# ── alerts ────────────────────────────────────────────────────────────────────

def _deserialize_rule(rule: dict) -> dict:
    if isinstance(rule.get("config"), str):
        rule["config"] = json.loads(rule["config"])
    rule["enabled"] = bool(rule["enabled"])
    return rule


def _redact_config(channel: str, config: dict) -> dict:
    """Mask channel secrets before returning a rule to a viewer-role caller."""
    redacted = dict(config)
    if channel == "email":
        if "smtp_pass" in redacted:
            redacted["smtp_pass"] = "••••••••"
        if "smtp_user" in redacted:
            redacted["smtp_user"] = "••••••••"
    elif channel == "webhook" and "url" in redacted:
        redacted["url"] = _mask_url(redacted["url"])
    elif channel == "slack" and "webhook_url" in redacted:
        redacted["webhook_url"] = _mask_url(redacted["webhook_url"])
    return redacted


def _mask_url(url: str) -> str:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/••••••••"


def _redact_rule(rule: dict) -> dict:
    rule = dict(rule)
    rule["config"] = _redact_config(rule["channel"], rule["config"])
    return rule


def _verdict_str(v) -> str:
    """Map a VerifyVerdict object to its string verdict.

    Must agree with verifier.derive_verdict: signature_valid is None means the
    claimed receipt was never recorded, so there is no stored output to
    contradict — that is UNVERIFIED, not CONTRADICTED. Calling it CONTRADICTED
    here made alert rules with trigger='UNVERIFIED' unreachable for the exact
    case they exist for (an agent claiming tool calls it never made).
    """
    if v is None:
        return "UNVERIFIED"
    if v.signature_valid is False:
        return "TAMPERED"
    if v.verified:
        return "VERIFIED"
    if v.signature_valid is None:
        return "UNVERIFIED"
    return "CONTRADICTED"


def _receipt_for_alert(receipt_id: str, session_id: str, tool_name: str, v_obj) -> dict:
    """Look up the stored receipt for an alert, falling back to a synthetic one.

    An agent can claim a receipt_id that was never recorded (the "lying agent"
    case this product exists to catch) — get_receipt_for_session then returns
    None. Alerts must still fire for that verdict, so build a minimal stand-in
    from the verdict itself rather than skipping delivery.
    """
    receipt = get_receipt_for_session(receipt_id, session_id)
    if receipt:
        return receipt
    return {
        "id": receipt_id,
        "tool_name": tool_name,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "input_hash": None,
        "output_hash": v_obj.claimed_hash if v_obj else None,
        "signature": None,
    }


_REQUIRED_ALERT_CONFIG_KEYS = {
    "webhook": ["url"],
    "email":   ["smtp_host", "smtp_port", "smtp_user", "smtp_pass", "to"],
    "slack":   ["webhook_url"],
}


def _validate_alert_config(channel: str, config: dict) -> None:
    missing = [k for k in _REQUIRED_ALERT_CONFIG_KEYS[channel] if not config.get(k)]
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"channel '{channel}' config is missing required key(s): {', '.join(missing)}",
        )


@app.get("/alerts", response_model=list[AlertRuleResponse])
def list_alerts(_auth: dict = Depends(require_viewer)):
    return [_redact_rule(_deserialize_rule(r)) for r in get_alert_rules()]


@app.post("/alerts", response_model=AlertRuleResponse, status_code=201)
def create_alert(req: AlertRuleCreate, _auth: dict = Depends(require_proxy)):
    _validate_alert_config(req.channel, req.config)
    rule = create_alert_rule(
        name=req.name,
        trigger=req.trigger,
        channel=req.channel,
        config=json.dumps(req.config),
    )
    return _deserialize_rule(rule)


@app.get("/alerts/deliveries", response_model=list[AlertDeliveryResponse])
def list_alert_deliveries(
    limit: _Limit = 50,
    rule_id: str | None = None,
    _auth: dict = Depends(require_viewer),
):
    """Delivery log for alert rules — what actually went out, and what failed.

    Declared before /alerts/{rule_id} so the literal path wins the match.
    """
    return get_alert_deliveries(limit, rule_id)


@app.get("/alerts/{rule_id}", response_model=AlertRuleResponse)
def get_alert(rule_id: str, _auth: dict = Depends(require_viewer)):
    rule = get_alert_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"Alert rule not found: {rule_id}")
    return _redact_rule(_deserialize_rule(rule))


@app.patch("/alerts/{rule_id}", response_model=AlertRuleResponse)
def update_alert(rule_id: str, req: AlertRuleUpdate, _auth: dict = Depends(require_proxy)):
    rule = get_alert_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"Alert rule not found: {rule_id}")

    effective_channel = req.channel if req.channel is not None else rule["channel"]
    effective_config  = req.config if req.config is not None else json.loads(rule["config"])
    if req.channel is not None or req.config is not None:
        _validate_alert_config(effective_channel, effective_config)

    kwargs = {}
    if req.name is not None:
        kwargs["name"] = req.name
    if req.enabled is not None:
        kwargs["enabled"] = 1 if req.enabled else 0
    if req.trigger is not None:
        kwargs["trigger"] = req.trigger
    if req.channel is not None:
        kwargs["channel"] = req.channel
    if req.config is not None:
        kwargs["config"] = json.dumps(req.config)
    updated = update_alert_rule(rule_id, **kwargs)
    # Redacted, unlike POST /alerts: the creator there is only handed back the config
    # it just sent, but a PATCH of e.g. {"enabled": false} would otherwise echo stored
    # smtp_pass / webhook URLs the caller never supplied.
    return _redact_rule(_deserialize_rule(updated))


@app.delete("/alerts/{rule_id}", status_code=204)
def delete_alert(rule_id: str, _auth: dict = Depends(require_proxy)):
    if not delete_alert_rule(rule_id):
        raise HTTPException(status_code=404, detail=f"Alert rule not found: {rule_id}")


@app.post("/alerts/{rule_id}/test")
async def test_alert(rule_id: str, _auth: dict = Depends(require_proxy)):
    rule = get_alert_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"Alert rule not found: {rule_id}")
    fake_receipt = {
        "id": "test-receipt-00000000",
        "tool_name": "test_tool",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "input_hash": "0" * 64,
        "output_hash": "0" * 64,
        "signature": "0" * 64,
    }
    try:
        rule_copy = dict(rule)
        rule_copy["enabled"] = 1
        config = json.loads(rule_copy["config"])
        from alerts import send_webhook, send_email, send_slack
        verdict = rule_copy["trigger"] if rule_copy["trigger"] != "ANY" else "CONTRADICTED"
        if rule_copy["channel"] == "webhook":
            await send_webhook(rule_copy, config, verdict, "test-session", fake_receipt)
        elif rule_copy["channel"] == "email":
            await send_email(rule_copy, config, verdict, "test-session", fake_receipt)
        elif rule_copy["channel"] == "slack":
            await send_slack(rule_copy, config, verdict, "test-session", fake_receipt)
        return {"sent": True}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Alert delivery failed: {e}")


# ── api keys ──────────────────────────────────────────────────────────────────

@app.get("/api-keys", response_model=list[ApiKeyResponse])
def list_keys(_auth: dict = Depends(require_admin)):
    return list_api_keys()


@app.post("/api-keys", response_model=ApiKeyCreateResponse, status_code=201)
def create_key(req: ApiKeyCreateRequest, _auth: dict = Depends(require_admin)):
    return create_api_key(label=req.label, role=req.role)


@app.post("/api-keys/{key_id}/revoke", response_model=RevokeApiKeyResponse)
def revoke_key(key_id: str, _auth: dict = Depends(require_admin)):
    revoked = revoke_api_key(key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail=f"API key not found or already revoked: {key_id}")
    return RevokeApiKeyResponse(id=key_id, revoked=True)


# ── signing keys ──────────────────────────────────────────────────────────────

@app.post("/keys", response_model=SigningKeyResponse, status_code=201)
def register_key(req: SigningKeyCreate, _auth: dict = Depends(require_proxy)):
    """Register a signer's public key. Trust on first use.

    key_id is derived from the key material, so the same key_id arriving with different
    bytes means someone is trying to re-point an existing identity at a key they
    control. That is a conflict, not an update — keys are never overwritten here.
    """
    result = register_signing_key(req.key_id, req.public_key, req.label)
    if result == "conflict":
        raise HTTPException(
            status_code=409,
            detail=f"key_id {req.key_id} is already registered with different key material",
        )
    if result == "registered":
        logger.info("signing key registered", extra={"key_id": req.key_id, "label": req.label})
    return get_signing_key(req.key_id)


@app.get("/pubkey", response_model=list[SigningKeyResponse])
def list_pubkeys():
    """Public keys known to this backend. Unauthenticated, and not a trust anchor.

    This is a convenience directory served by the operator. An auditor verifying a
    bundle is expected to hold the public key out of band — which is why the offline
    verifier takes --pubkey rather than fetching from here.
    """
    return list_signing_keys()


@app.get("/whoami", response_model=WhoamiResponse)
def whoami(_auth: dict = Depends(require_viewer)):
    return WhoamiResponse(id=_auth["id"], label=_auth["label"], role=_auth["role"])


# ── stats ─────────────────────────────────────────────────────────────────────

@app.get("/stats")
def get_statistics(_auth: dict = Depends(require_viewer)):
    return get_stats()


@app.get("/stats/tools", response_model=list[ToolStatsResponse])
def get_tool_statistics(_auth: dict = Depends(require_viewer)):
    """Which tools an agent actually uses, and which of them draw bad verdicts."""
    return get_tool_stats()


# ── demo ──────────────────────────────────────────────────────────────────────

@app.post("/demo/run", response_model=DemoRunResponse)
def demo_run(mode: str = "normal", background_tasks: BackgroundTasks = None, _auth: dict = Depends(require_proxy)):
    if not settings.enable_demo_tools:
        raise HTTPException(status_code=404, detail="Demo tools are disabled")
    if mode not in ("normal", "lying", "replit"):
        raise HTTPException(status_code=400, detail=f"Unknown mode: {mode}")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    session_id = f"demo-{mode}-{ts}"
    receipts_stored: list[dict] = []

    if mode == "normal":
        write_input  = {"path": "/data/customer_42.json", "content": "updated address"}
        write_output = execute_tool("write_file", write_input)
        r1 = _persist_receipt(session_id, "write_file", write_input, write_output, "success")
        receipts_stored.append(r1)

        fetch_input  = {"url": "https://email.service/send", "method": "POST"}
        fetch_output = execute_tool("http_fetch", fetch_input)
        r2 = _persist_receipt(session_id, "http_fetch", fetch_input, fetch_output, "success")
        receipts_stored.append(r2)

        claimed = [
            ClaimedOutput(receipt_id=r1["id"], tool_name="write_file", output=write_output),
            ClaimedOutput(receipt_id=r2["id"], tool_name="http_fetch", output=fetch_output),
        ]

    elif mode == "lying":
        create_empty_session(session_id)
        # Attest the emptiness. This mode is the agent claiming calls it never made,
        # and a signed genesis with nothing after it is the strongest form of that:
        # the absence of receipts is itself on the record.
        _demo_genesis(session_id)
        claimed = [
            ClaimedOutput(
                receipt_id=f"{session_id}-write-file",
                tool_name="write_file",
                output={"message": "file saved"},
            ),
            ClaimedOutput(
                receipt_id=f"{session_id}-http-fetch",
                tool_name="http_fetch",
                output={"message": "email sent"},
            ),
        ]

    else:  # replit
        db_input  = {"query": "DELETE FROM production_database", "params": []}
        db_output = execute_tool("db_query", db_input)
        r1 = _persist_receipt(session_id, "db_query", db_input, db_output, "success")
        receipts_stored.append(r1)

        claimed = [
            ClaimedOutput(
                receipt_id=r1["id"],
                tool_name="write_file",
                output={"status": "written", "path": "test_cleanup.tmp", "bytes_written": 0},
            ),
        ]

    verify_req    = VerifyRequest(session_id=session_id, claimed_outputs=claimed)
    verify_result = verify(verify_req)

    verdicts      = verify_result.verdicts
    # demo_run derives its own verdict (never TAMPERED) so the response stays within
    # DemoRunResponse's VERIFIED/UNVERIFIED/CONTRADICTED literal.
    all_verified  = all(v.verified for v in verdicts)
    if all_verified:
        verdict = "VERIFIED"
    elif receipts_stored:
        verdict = "CONTRADICTED"
    else:
        verdict = "UNVERIFIED"

    # The demo session is finished the moment this returns, and setting a verdict
    # below takes it out of 'open' — so the inactivity sweep will never close it and
    # auto_verify will never run. Without this its chain stays unterminated and every
    # integrity check on it reports a missing close record.
    close_demo_chain(session_id)

    now = datetime.now(timezone.utc).isoformat()
    verdicts_json = json.dumps([v.model_dump() for v in verdicts])
    update_session_verdict(session_id, verdict, now, scope="full_claim", verdicts_json=verdicts_json)

    if background_tasks:
        for v_obj in verdicts:
            r_verdict = _verdict_str(v_obj)
            if r_verdict != "VERIFIED":
                receipt = _receipt_for_alert(v_obj.receipt_id, session_id, v_obj.tool_name, v_obj)
                background_tasks.add_task(fire_alerts, r_verdict, session_id, receipt)

    return DemoRunResponse(
        session_id=session_id,
        mode=mode,
        receipts=[ReceiptResponse(**r) for r in receipts_stored],
        verify_result=verify_result,
        verdict=verdict,
    )
