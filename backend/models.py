from __future__ import annotations
from typing import Any, Literal
from pydantic import BaseModel


class ToolCallRequest(BaseModel):
    tool_name: str
    tool_input: dict[str, Any]
    session_id: str


class SignedReceipt(BaseModel):
    """A receipt as signed by the party that observed the tool call.

    Every field here except `signature` is inside the signed region defined by
    docs/RECEIPT_FORMAT.md, so none of them can be edited without invalidating the
    signature. `receipt_hash` is deliberately absent: it is derived from the rest and
    the backend recomputes it rather than trusting a submitted value.
    """
    schema_version: int
    id: str
    session_id: str
    seq: int
    prev_hash: str
    tool_name: str
    timestamp: str
    input_hash: str
    output_hash: str
    status: Literal["success", "error"]
    key_id: str
    sig_alg: str
    signature: str


class ToolRecordRequest(SignedReceipt):
    """An already-executed, already-signed tool call to be stored.

    Used by the MCP proxy: the upstream MCP server ran the tool, the proxy captured
    the real input/output and signed a receipt for it on the agent's host. The backend
    executes nothing and signs nothing — it verifies the signature, checks the payloads
    hash to the signed values, and stores the result.
    """
    tool_input: dict[str, Any]
    tool_output: dict[str, Any]


class ChainRecordRequest(BaseModel):
    """A signed genesis or close record marking the ends of a session's chain."""
    schema_version: int
    kind: Literal["genesis", "close"]
    session_id: str
    seq: int
    prev_hash: str
    timestamp: str
    receipt_count: int
    key_id: str
    sig_alg: str
    signature: str


class ReceiptResponse(SignedReceipt):
    receipt_hash: str
    verdict:     str             | None = None
    tool_input:  dict[str, Any] | None = None
    tool_output: dict[str, Any] | None = None


class SigningKeyCreate(BaseModel):
    key_id: str
    public_key: str
    label: str


class SigningKeyResponse(BaseModel):
    key_id: str
    public_key: str
    label: str
    registered_at: str
    retired_at: str | None = None


class ReceiptIntegrityResponse(BaseModel):
    """Signature-only integrity check on one stored receipt.

    `integrity` is deliberately not one of the claim verdicts (VERIFIED /
    CONTRADICTED / …): this says nothing about whether the agent's claim matched,
    only whether the stored row is still the row that was signed.
    """
    receipt_id: str
    session_id: str
    tool_name: str
    signature_valid: bool
    content_valid: bool
    # Whether this receipt still sits correctly in its session's hash chain. A receipt
    # can be individually intact while the chain around it has had a row deleted.
    chain_valid: bool
    chain_problems: list[str] = []
    key_id: str
    demo_key: bool = False
    integrity: Literal["INTACT", "TAMPERED"]


class ClaimedOutput(BaseModel):
    receipt_id: str
    tool_name: str
    output: dict[str, Any]


class VerifyRequest(BaseModel):
    session_id: str
    claimed_outputs: list[ClaimedOutput]


class VerifyVerdict(BaseModel):
    receipt_id: str
    tool_name: str
    verified: bool
    claimed_hash: str
    actual_hash: str | None
    signature_valid: bool | None
    reason: str | None = None


class VerifyResponse(BaseModel):
    session_id: str
    verdicts: list[VerifyVerdict]
    # Receipts stored for the session that the claim never mentioned. Only
    # populated by full-claim reconciliation, where the claim is meant to be
    # the agent's complete report.
    unclaimed_receipt_ids: list[str] = []


class DemoRunResponse(BaseModel):
    session_id: str
    mode: str
    receipts: list[ReceiptResponse]
    verify_result: VerifyResponse
    verdict: Literal["VERIFIED", "UNVERIFIED", "CONTRADICTED"]


class SessionResponse(BaseModel):
    session_id: str
    created_at: str
    last_activity: str
    closed_at: str | None = None
    status: str
    auto_verdict: str | None = None
    auto_verified_at: str | None = None
    receipt_count: int
    verification_scope: str | None = None  # 'signature_only' | 'full_claim' | None
    full_claim_verdicts: list | None = None


class CloseSessionResponse(BaseModel):
    session_id: str
    status: str
    receipt_count: int
    auto_verify_scheduled: bool


class AlertRuleCreate(BaseModel):
    name: str
    trigger: Literal["CONTRADICTED", "TAMPERED", "UNVERIFIED", "ANY"]
    channel: Literal["webhook", "email", "slack"]
    config: dict[str, Any]


class AlertRuleUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    trigger: Literal["CONTRADICTED", "TAMPERED", "UNVERIFIED", "ANY"] | None = None
    channel: Literal["webhook", "email", "slack"] | None = None
    config: dict[str, Any] | None = None


class AlertRuleResponse(BaseModel):
    id: str
    name: str
    enabled: bool
    trigger: str
    channel: str
    config: dict[str, Any]
    created_at: str


class ToolStatsResponse(BaseModel):
    tool_name: str
    calls: int
    errors: int
    verified: int
    contradicted: int
    tampered: int
    last_seen: str


class AlertDeliveryResponse(BaseModel):
    id: str
    rule_id: str
    rule_name: str | None = None   # None if the rule has since been deleted
    channel: str | None = None
    session_id: str
    receipt_id: str
    verdict: str
    status: Literal["sent", "failed"]
    error: str | None = None
    created_at: str


class ApiKeyResponse(BaseModel):
    id: str
    label: str
    role: str
    created_at: str
    revoked_at: str | None = None


class RevokeApiKeyResponse(BaseModel):
    id: str
    revoked: bool


class ApiKeyCreateRequest(BaseModel):
    label: str
    role: Literal["viewer", "proxy", "admin"]


class ApiKeyCreateResponse(ApiKeyResponse):
    key: str


class WhoamiResponse(BaseModel):
    id: str
    label: str
    role: str
