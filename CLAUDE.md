# CLAUDE.md

This file is for Claude Code when working in this repository.

## Project summary

Receipts is an audit layer for AI tool use.

- The MCP proxy forwards real tool calls to real upstream MCP servers.
- The backend signs and stores the resulting tool input/output as receipts.
- Verification compares agent claims with stored receipts and records verdicts.
- The dashboard shows the ledger, sessions, reconciliation, alerts, help, and settings.

## Important invariants

- Do not trust the agent's self-report. Verification must come from stored receipts.
- Do not let the backend sign production receipts. A store that can sign is a store that can forge, and the whole argument for the product collapses.
- Chain continuity is NOT enforced at write time. Gaps are a verifier finding; enforcing them would make the store the chain authority and would drop a proxy's spooled replays.
- Genesis and close records live in `session_chain`, never in `receipts` — in `receipts` they would skew stats and count as unclaimed receipts in verify-claim.
- `/tools/record` is the production receipting path. It STORES already-signed calls; it does not sign. The proxy signs on the agent's host with a key the backend never holds — that is what makes a receipt evidence rather than a checksum.
- `/tools/call` is demo-only mock execution and is gated by `ENABLE_DEMO_TOOLS`.
- `signature_only` and `full_claim` are different scopes. Do not overwrite a richer `full_claim` verdict with a later signature-only sweep.
- A `full_claim` claim must be complete. `verify-claim` escalates VERIFIED to CONTRADICTED when the session holds receipts the claim never mentioned, and returns them as `unclaimed_receipt_ids`.
- The `verify-claim` endpoint guards against circular re-verification: if a `full_claim` verdict already exists, it returns the stored verdict rather than re-running (re-running uses stored receipts as the claim source, which always collapses to VERIFIED). Pass `?force=true` to override.
- The dashboard is a SPA with no router. Views live in `frontend/src/App.jsx`.
- The frontend bundle must not ship backend secrets. In production nginx injects the proxy key header.
- The real upstream result is ALWAYS returned to the agent, even if receipting fails — backend outages must not break agent tools.
- Raw API keys are never stored. Only SHA-256 hashes live in the `api_keys` table.

## Code map

### Receipt format (shared)

- `receipts_core/receipt.py` — canonical serialisation, Ed25519 sign/verify, per-session
  hash chain (`build_receipt`, `build_chain_record`, `verify_chain`, `verify_content`)
- `receipts_core/keys.py` — keypair generation, PEM load-or-create at 0600, `key_id`
  derivation, base64 public-key encoding
- `docs/RECEIPT_FORMAT.md` — the format spec. It is the contract; `receipts_core/` is one
  implementation. Changing canonical bytes, signed-region fields, or chain rules requires
  a `SCHEMA_VERSION` bump and new vectors.
- `tests/fixtures/vectors.json` — published test vectors (fixed key, genesis + 2 receipts
  + close). `tests/test_signing.py` asserts they reproduce exactly.

Imported by the backend, the MCP proxy, and the offline verifier. It must stay
dependency-light (`cryptography` only) — no FastAPI, no MCP SDK.

### Backend

- `backend/main.py` — FastAPI routes, lifespan startup, timeout loop, alerts, demo run, rate limiting setup
- `backend/database.py` — SQLite schema (receipts, session_chain, signing_keys, sessions, api_keys, alert_rules), CRUD, session state, chain head, alert rules
- `backend/signer.py` — Ed25519 verification against registered public keys; holds only the demo signing key used by `/tools/call` and `/demo/run`
- `backend/verifier.py` — claim verification (`run_verify`) and session verdict derivation (`derive_verdict`)
- `backend/auto_verify.py` — signature + hash-chain verification for session close / inactivity; skips sessions with existing full_claim verdicts
- `backend/alerts.py` — alert delivery: webhook (httpx), email (SMTP/STARTTLS with IPv4 resolution), Slack (Block Kit)
- `backend/auth.py` — bearer / X-API-Key auth, three-tier role hierarchy (viewer < proxy < admin), bootstrap key seeding from `API_KEYS` env
- `backend/settings.py` — pydantic-settings env-based config; no signing secret (the proxy holds the key), only `DEMO_KEY_PATH` for the in-process demo tools
- `backend/tools.py` — built-in demo tools (`write_file`, `http_fetch`, `db_query`) + `execute_tool()` dispatcher
- `backend/models.py` — Pydantic v2 request/response schemas (ToolCallRequest, ToolRecordRequest, ReceiptResponse, ClaimedOutput, VerifyRequest, VerifyVerdict, VerifyResponse, DemoRunResponse, SessionResponse, CloseSessionResponse, AlertRule*)
- `backend/logging_config.py` — structured JSON logging (JsonFormatter), context fields merged from `extra={}`, `prefers-reduced-motion` respected
- `backend/Dockerfile` — Python 3.12-slim, uvicorn, healthcheck on `/healthz`

### Frontend

- `frontend/src/App.jsx` — all dashboard views and state (~2300 lines, inline-styled)
  - Design tokens: CSS variables (`--bg`, `--surface`, `--green`, `--red`, `--amber`, `--blue`, `--mono`, `--sans`)
  - Views: LedgerView, SessionsView, ReconciliationView, AlertsView, HelpView, SettingsView
  - Shared components: Sidebar, Header, Toast, OfflineBanner, Pill, Dot, JsonHighlight, StatCard, LedgerRow, ReceiptCard
  - `apiFetch()` injects `VITE_RECEIPTS_VIEWER_KEY` during local dev
- `frontend/src/animations.js` — `countUp()` (easeOutQuart via rAF)
- `frontend/src/index.css` — CSS variables, keyframe animations (row-highlight, pill-in, view transitions, toast, skeleton-pulse, spin), reduced-motion media query
- `frontend/src/App.css` — legacy Vite scaffold styles (unused by dashboard)
- `frontend/nginx.conf` — production SPA + API reverse proxy; envsubst injects `${BACKEND_HOST}` and `${PROXY_KEY}` at container start
- `frontend/vite.config.js` — dev proxy rules for `/demo`, `/tools`, `/receipts`, `/verify`, `/stats`, `/sessions`, `/alerts`, `/api-keys`
- `frontend/Dockerfile` — Node 20 build stage → nginx 1.27 serve stage

### MCP proxy

- `receipts_mcp/server.py` — stdio MCP server entrypoint; connects upstreams via `ClientSessionGroup`, falls back to demo tools
- `receipts_mcp/proxy.py` — upstream forwarding (`call_and_record`), receipting (`record_receipt`), session close at shutdown (`close_session`), tool namespacing (`<server>__<tool>`), result normalization
- `receipts_mcp/config.py` — `ProxySettings` (pydantic-settings), `load_upstreams()` with `${ENV_VAR}` expansion, transport support (stdio/sse/streamable_http)
- `receipts_mcp/upstreams.json.example` — example upstream config (filesystem + github)
- `receipts_mcp/__init__.py` — package marker
- `receipts_mcp/__main__.py` — `python -m receipts_mcp` entry

### Tests

- `tests/test_verification.py` — verification logic, receipt-ID requirements, repeated tool calls, output mismatches, tampered signatures, cross-session rejection, tool name mismatch, all three demo modes, auto-verify (VERIFIED/TAMPERED/empty session), session timeout detection, explicit close endpoint, `/tools/record` signing, auth enforcement (401/403/200)
- `tests/test_proxy.py` — real upstream via `tests/fixtures/mock_upstream.py`, proxy forwarding + receipting, namespacing, error recording, shutdown session close
- `tests/test_export.py` — CSV/JSON ledger export (payload redaction, session filter, bad format)
- `tests/test_integrity.py` — per-receipt integrity endpoint (intact, edited payload, swapped hash, 404)
- `tests/test_deliveries.py` — alert delivery log (rule join, failures, deleted rules, route ordering)
- `tests/test_tool_stats.py` — per-tool call/error/verdict aggregation
- `tests/fixtures/mock_upstream.py` — minimal stdio MCP server exposing `echo` tool
- `test_mcp.py` — smoke test against a live backend (receipting path, session visibility, auth)

## Working rules

- Prefer the repo's existing patterns. This codebase is intentionally direct and low abstraction.
- Keep backend and README docs in sync with actual endpoints and behavior.
- Do not rename verdicts or scopes casually. `VERIFIED`, `UNVERIFIED`, `CONTRADICTED`, and `TAMPERED` are used across backend and UI.
- If you touch verification logic, update the session scope handling and the dashboard labels together.
- If you touch auth or settings, make sure the Quick Start, `.env.example`, and container defaults still line up.
- If you touch the proxy, keep the "real result still returns even if receipting fails" behavior intact.
- If you add an endpoint, update `frontend/vite.config.js` proxy rules and `frontend/nginx.conf` location regex.
- If you add a model, update `backend/models.py` and the response type annotation on the route.

## Local commands

```bash
# Install backend and proxy dependencies
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run the backend
cd backend
API_KEYS="dashboard:viewer:devviewer,proxy:proxy:devproxy" \
python3 -m uvicorn main:app --reload

# Run the frontend
cd frontend
npm install
echo "VITE_RECEIPTS_VIEWER_KEY=devproxy" > .env.local
npm run dev

# Run tests
python -m pytest

# Smoke test the backend receipting path
python3 test_mcp.py

# Run the MCP proxy (standalone)
python3 -m receipts_mcp

# Run demo scenarios
python3 demo_agent.py --mode normal
python3 demo_agent.py --mode lying
python3 demo_agent.py --mode replit

# Docker deployment
cp .env.example .env  # fill in secrets
docker compose up --build
```

## Frontend notes

- The app is dashboard-only. There is no landing page or routing library.
- All views are in `App.jsx`: ledger, sessions, reconciliation, alerts, help, settings.
- `apiFetch()` injects `VITE_RECEIPTS_VIEWER_KEY` during local dev.
- The Live Ledger polls `/stats`, `/receipts/all`, and `/sessions` every 3s (toggleable auto-refresh).
- Ledger supports search (session/tool name), verdict filter, time filter, and pagination (20 rows/page).
- New receipt rows are highlighted amber for 2 seconds via `.row-new` keyframe.
- Stats count up from 0 on first load (once, tracked by `hasCountedRef`).
- Reconciliation uses `/sessions/{id}/verify-claim`, not `/verify`, so verdicts persist with `scope='full_claim'`.
- If a session already has a `full_claim` verdict, the reconciliation view shows the stored verdict without re-running.
- View transitions: 150ms exit → swap → 200ms enter (opacity fade).
- Design rule: zero emojis. Status indicators use CSS dots and color.

## Backend notes

- `backend/main.py` exposes:
  - `/tools/record` and `/tools/call`
  - `/verify`
  - `/sessions`, `/sessions/{id}`, `/sessions/{id}/close`, `/sessions/{id}/verify-claim`
  - `/receipts/all`, `/receipts/{session_id}`, `/receipts/export`, `/receipts/{id}/integrity`
  - `/stats`, `/stats/tools`
  - `/alerts`, `/alerts/deliveries`, `/alerts/{id}`, `/alerts/{id}/test`
  - `/demo/run`
  - `/api-keys`, `/api-keys/{id}/revoke` (admin-only)
  - `/healthz` and `/readyz`
- API keys are stored hashed only. Bootstrap keys come from `API_KEYS`. Revocation
  (`/api-keys/{id}/revoke`) sets `revoked_at`; revoked keys are rejected at auth time.
- The background timeout loop closes stale sessions after `INACTIVITY_TIMEOUT_SECONDS` (default 30s) of inactivity.
- `auto_verify()` is signature-only and should not stamp intact receipts as verified rows (only tampered rows get a verdict written).
- `auto_verify()` skips sessions with an existing `full_claim` verdict to avoid overwriting richer verdicts.
- Rate limiting: global per-client-IP via slowapi, default `120/minute`.
- Structured JSON logging: every log line is a JSON object with `ts`, `level`, `logger`, `message`, and context fields (session_id, tool_name, verdict, etc.).
- The backend holds no production signing key. `/tools/record` verifies submitted signatures against keys registered at `POST /keys` and rejects what does not verify; only `/tools/call` and `/demo/run` sign, with the loudly-labelled demo key.
- CORS origins are configurable; default `*` in dev, locked down in production.

## Proxy notes

- Upstream tools are namespaced as `<server>__<tool>`.
- If no upstreams file exists, the proxy falls back to `write_file`, `http_fetch`, and `db_query`.
- `receipts_mcp/upstreams.json` supports `stdio`, `sse`, and `streamable_http` transports.
- `${ENV_VAR}` references inside upstream configs are expanded at runtime.
- Each proxy process uses one `mcp-<hex>` session ID, closed via `/sessions/{id}/close` at shutdown so auto-verify runs immediately instead of after the inactivity sweep.
- `record_receipt()` never raises — receipting is best-effort relative to returning the agent's result.
- A 401/403 from the backend during receipting is logged as an error (misconfigured key) so it's not silently mistaken for a transient outage.
- Upstream timeouts default to 60s (`TOOL_TIMEOUT_SECONDS`); backend POST timeout defaults to 5s (`RECORD_TIMEOUT_SECONDS`).

## Alert notes

- Alert rules are stored in the `alert_rules` SQLite table.
- Each rule has: name, trigger (`CONTRADICTED`/`TAMPERED`/`UNVERIFIED`/`ANY`), channel (`webhook`/`email`/`slack`), config (channel-specific JSON), enabled flag.
- Alerts fire as background tasks after verification verdicts.
- Email delivery uses SMTP/STARTTLS with forced IPv4 resolution (avoids Docker bridge IPv6 issues).
- The `/alerts/{id}/test` endpoint sends a test alert with a fake receipt.
- Webhook payload includes: event, verdict, session_id, receipt_id, tool_name, timestamp, hashes, signature, key_id, source (`receipts-v2`).
