# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Receipt schema v2 — Ed25519 signatures and per-session hash chaining (breaking)

Until now the backend signed receipts with HMAC-SHA256 under a shared `RECEIPT_SECRET`,
which meant verifying a receipt required the key that could forge it, and the party
storing the records was the party signing them. A receipt was an integrity checksum, not
evidence. This round changes that.

**Breaking:**

- Receipts are signed with Ed25519. `hmac_signature` is now `signature`, joined by
  `sig_alg`, `key_id`, `seq`, `prev_hash`, `schema_version`, and `receipt_hash`. The
  rename reaches the ledger export columns, the webhook/Slack/email alert payloads
  (`source` is now `receipts-v2`, and `key_id` is included so a consumer can tell which
  public key to check against), and the dashboard.
- `POST /tools/record` no longer signs. It stores an already-signed receipt and rejects
  what it cannot verify: unknown `key_id` (401), bad signature or payloads that do not
  hash to the signed values (422), unsupported `schema_version`/`sig_alg` (400), and
  replays (409). Chain continuity is deliberately not enforced — a gap is a finding for
  the verifier, not a write error.
- `RECEIPT_SECRET` is gone, along with the production startup check on it. The backend
  holds no production signing key at all.
- Pre-v2 receipts are moved to a `receipts_v1` table on first startup and are served by
  nothing. They cannot be verified under the new format and there is no compatibility
  path (see `docs/RECEIPT_FORMAT.md` §7).

**Added:**

- `receipts_core/` — the shared format implementation, importable by the backend, the
  proxy, and (next) the offline verifier, with `cryptography` as its only dependency.
- `docs/RECEIPT_FORMAT.md` — the format published as a spec, with test vectors that pin
  exact signature bytes so an independent verifier in another language has something to
  check itself against.
- Per-session hash chains: a signed genesis record, `seq`/`prev_hash` on every receipt,
  and a signed close record pinning the final sequence and count. Deleting a row from
  SQLite used to leave no trace; it now leaves a gap, and truncating the tail is caught
  by the close record. Genesis means an empty session is attested rather than being
  indistinguishable from one whose receipts were all removed.
- `POST /keys` (register a signer's public key, trust on first use — a `key_id` arriving
  with different key material is a 409, never an overwrite) and unauthenticated
  `GET /pubkey`. The directory is a convenience, not a trust anchor.
- `POST /sessions/{id}/chain` for genesis and close records.
- `GET /receipts/{id}/integrity` now reports `chain_valid`, `chain_problems`, `key_id`,
  and `demo_key`; `auto_verify` walks the chain and returns `TAMPERED` on damage.
- `LICENSE` (Apache-2.0) and `SECURITY.md`.

**Demo path:** `/tools/call` and `/demo/run` execute mock tools in the backend, so
nothing else is in a position to sign for them. They use a separate key at
`DEMO_KEY_PATH`, labelled "DEMO KEY — signed by the backend, not evidence", surfaced as
`demo_key` on the integrity endpoint and warned about at startup.

## [0.2.0]

### Round 2 — regression fix, provisioning/CI, alert reliability, audit integrity, resilience

- Fixed a regression from the previous round: `verify_receipt_content` was misclassifying
  receipts with legacy/NULL `tool_input`/`tool_output` columns as `TAMPERED`.
- Added `POST /api-keys` to mint new API keys (the previous round shipped revoke/list
  but no way to provision a new key afterward) and `GET /whoami` for self-lockout warnings.
- Added a CI workflow (`.github/workflows/ci.yml`) running the full backend test suite,
  frontend lint, and frontend build on every push/PR; fixed `publish.yml` to run the full
  test suite instead of a subset.
- Alert delivery is now persisted (`alert_deliveries` table), deduplicated across
  `auto_verify`/`verify`/`verify-claim` call paths, and retried once before being
  recorded as failed.
- Fixed the ledger and audit-report export silently capping at 50 receipts; added a
  fetch-limit control and a truncation indicator.
- Fixed several remaining silent-failure spots in the dashboard (Sessions/Reconciliation/
  Alerts views, session-close, API-key revoke).
- SQLite connections now run in WAL mode with a busy_timeout, and are explicitly closed.
- The MCP proxy now retries a failed receipt POST and upstream connection once, and logs
  an aggregate "N of M calls not receipted" warning at shutdown instead of only per-call
  warnings.
- Documented the `http` transport alias and four previously-undocumented env vars in
  README/`.env.example`; added upper-bound version pins to dependencies.

### Round 1 — hardening pass (commit `cb70ce8`)

- Gated `/demo/run` behind `ENABLE_DEMO_TOOLS`; redacted alert channel secrets (SMTP
  password, webhook/Slack URLs) from viewer-role reads.
- Added `verify_receipt_content` to catch direct database edits to raw `tool_input`/
  `tool_output` that leave the hash columns untouched.
- Added API key revocation (`GET/POST /api-keys/{id}/revoke`, admin-only).
- `ENVIRONMENT` is now a strict `Literal["development", "production"]` so a typo fails
  startup instead of silently falling back to the dev signing secret.
- Fixed alerts never firing when an agent claims a `receipt_id` that was never recorded
  (the "lying agent" case), across `/verify`, `/verify-claim`, and `/demo/run`.
- Fixed ledger pagination dead-ends, silent auth-error swallowing in the dashboard,
  fire-and-forget tamper alerts, and a proxy crash on a malformed upstream config entry.
- Added a manual "close session" action, real alert-delivery logging/status checks/config
  validation, an admin-gated Settings API-keys section, delete confirmations, keyboard
  accessibility on the ledger/sessions accordions, and persisted UI preferences.
- Added test coverage for alerts, rate limiting, CORS, `verify-claim?force=true`, and
  `/readyz`'s failure branch; fixed stale docs; added container healthchecks.
