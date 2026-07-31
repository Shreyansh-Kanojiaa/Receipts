import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from settings import get_settings


def _resolve_db_path() -> Path:
    """Parse the sqlite:/// URL from settings into a filesystem path.

    Only the sqlite form is supported today; a future Postgres DSN would branch here.
    Relative URLs resolve against the backend/ directory so the default matches the
    historical ``backend/receipts.db`` location.
    """
    url = get_settings().database_url
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///"):]
        path = Path(raw)
        if not path.is_absolute():
            path = Path(__file__).parent / path
        return path
    # Non-sqlite URLs are not yet supported by this module.
    return Path(__file__).parent / "receipts.db"


# Module global so tests can monkeypatch it directly; get_connection reads it at call time.
DB_PATH = _resolve_db_path()


@contextmanager
def get_connection():
    """Open a connection for one unit of work, then commit/rollback and close it.

    WAL mode lets readers and writers proceed concurrently instead of blocking on
    the single rollback-journal lock; busy_timeout gives a writer that does contend
    a chance to retry instead of raising 'database is locked' immediately. Every
    call site already uses `with get_connection() as conn:`, so becoming a
    @contextmanager here is a drop-in change — no call sites need to change.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS receipts (
                id             TEXT PRIMARY KEY,
                session_id     TEXT NOT NULL,
                tool_name      TEXT NOT NULL,
                timestamp      TEXT NOT NULL,
                input_hash     TEXT NOT NULL,
                output_hash    TEXT NOT NULL,
                status         TEXT NOT NULL CHECK(status IN ('success', 'error')),
                hmac_signature TEXT NOT NULL,
                verdict        TEXT,
                tool_input     TEXT,
                tool_output    TEXT
            )
        """)
        for col in ("verdict TEXT", "tool_input TEXT", "tool_output TEXT"):
            try:
                conn.execute(f"ALTER TABLE receipts ADD COLUMN {col}")
            except Exception:
                pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id          TEXT PRIMARY KEY,
                created_at          TEXT NOT NULL,
                last_activity       TEXT NOT NULL,
                closed_at           TEXT,
                status              TEXT NOT NULL DEFAULT 'open',
                auto_verdict        TEXT,
                auto_verified_at    TEXT,
                receipt_count       INTEGER DEFAULT 0,
                verification_scope  TEXT,
                full_claim_verdicts TEXT
            )
        """)
        for col in ("verification_scope TEXT", "full_claim_verdicts TEXT"):
            try:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {col}")
            except Exception:
                pass
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session ON receipts(session_id)"
        )

        # API keys. Only SHA-256 hashes are stored, never raw keys. tenant_id is
        # nullable today (single-tenant) so multi-tenancy can slot in later without
        # a meaning-changing migration.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_keys (
                id          TEXT PRIMARY KEY,
                key_hash    TEXT NOT NULL UNIQUE,
                label       TEXT NOT NULL,
                role        TEXT NOT NULL CHECK(role IN ('proxy', 'viewer', 'admin')),
                tenant_id   TEXT,
                created_at  TEXT NOT NULL,
                revoked_at  TEXT
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_key_hash ON api_keys(key_hash)"
        )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS alert_rules (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                enabled     INTEGER NOT NULL DEFAULT 1,
                trigger     TEXT NOT NULL,
                channel     TEXT NOT NULL,
                config      TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )
        """)

        # Records every alert delivery attempt (sent or failed), keyed so the same
        # underlying event (rule + session + receipt + verdict) is only delivered once
        # even if multiple verification paths fire for it (auto_verify, /verify,
        # /sessions/{id}/verify-claim).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS alert_deliveries (
                id          TEXT PRIMARY KEY,
                rule_id     TEXT NOT NULL,
                session_id  TEXT NOT NULL,
                receipt_id  TEXT NOT NULL,
                verdict     TEXT NOT NULL,
                status      TEXT NOT NULL CHECK(status IN ('sent', 'failed')),
                error       TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_delivery_identity
               ON alert_deliveries(rule_id, session_id, receipt_id, verdict)
               WHERE status = 'sent'"""
        )
        conn.commit()


# ── api keys ──────────────────────────────────────────────────────────────────

def insert_api_key(id: str, key_hash: str, label: str, role: str,
                   created_at: str, tenant_id: str | None = None) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO api_keys
               (id, key_hash, label, role, tenant_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (id, key_hash, label, role, tenant_id, created_at),
        )
        conn.commit()


def get_api_key_by_hash(key_hash: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL",
            (key_hash,),
        ).fetchone()
        return dict(row) if row else None


def count_api_keys() -> int:
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM api_keys").fetchone()["n"]


def list_api_keys() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, label, role, created_at, revoked_at FROM api_keys ORDER BY created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def revoke_api_key(key_id: str) -> bool:
    now = _now()
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, key_id),
        )
        conn.commit()
    return cursor.rowcount > 0


# ── receipts ──────────────────────────────────────────────────────────────────

def insert_receipt(receipt: dict) -> None:
    import json as _json
    row = dict(receipt)
    for key in ("tool_input", "tool_output"):
        if key in row and isinstance(row[key], (dict, list)):
            row[key] = _json.dumps(row[key])
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO receipts
               (id, session_id, tool_name, timestamp, input_hash, output_hash,
                status, hmac_signature, tool_input, tool_output)
               VALUES
               (:id, :session_id, :tool_name, :timestamp, :input_hash, :output_hash,
                :status, :hmac_signature, :tool_input, :tool_output)""",
            {**row, "tool_input": row.get("tool_input"), "tool_output": row.get("tool_output")},
        )
        conn.commit()


def update_receipt_verdict(receipt_id: str, verdict: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE receipts SET verdict = ? WHERE id = ?",
            (verdict, receipt_id),
        )
        conn.commit()


def _deserialize(row: dict) -> dict:
    import json as _json
    for key in ("tool_input", "tool_output"):
        if isinstance(row.get(key), str):
            try:
                row[key] = _json.loads(row[key])
            except Exception:
                pass
    return row


def get_receipts_for_session(session_id: str) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM receipts WHERE session_id = ? ORDER BY timestamp ASC",
            (session_id,),
        ).fetchall()
    return [_deserialize(dict(row)) for row in rows]


def get_all_receipts(limit: int = 50) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM receipts ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_deserialize(dict(row)) for row in rows]


def get_receipt(receipt_id: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
    return _deserialize(dict(row)) if row else None


def get_receipt_for_session(receipt_id: str, session_id: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM receipts WHERE id = ? AND session_id = ?",
            (receipt_id, session_id),
        ).fetchone()
    return _deserialize(dict(row)) if row else None


# ── sessions ──────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def upsert_session(session_id: str) -> bool:
    """Insert or update a session row. Returns True if the session is new."""
    now = _now()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT session_id FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO sessions
                   (session_id, created_at, last_activity, status, receipt_count)
                   VALUES (?, ?, ?, 'open', 1)""",
                (session_id, now, now),
            )
            conn.commit()
            return True
        conn.execute(
            """UPDATE sessions
               SET last_activity = ?, receipt_count = receipt_count + 1
               WHERE session_id = ?""",
            (now, session_id),
        )
        conn.commit()
        return False


def create_empty_session(session_id: str) -> bool:
    """Create a session with zero receipts. Returns True if created, False if already exists."""
    now = _now()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT session_id FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if existing is not None:
            return False
        conn.execute(
            """INSERT INTO sessions
               (session_id, created_at, last_activity, status, receipt_count)
               VALUES (?, ?, ?, 'open', 0)""",
            (session_id, now, now),
        )
        conn.commit()
        return True


def close_session(session_id: str) -> dict | None:
    """Mark a session closed. Returns the updated session row or None."""
    now = _now()
    with get_connection() as conn:
        conn.execute(
            "UPDATE sessions SET status = 'closed', closed_at = ? WHERE session_id = ? AND status = 'open'",
            (now, session_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return dict(row) if row else None


def _deserialize_session(row: dict) -> dict:
    import json as _json
    if isinstance(row.get("full_claim_verdicts"), str):
        try:
            row["full_claim_verdicts"] = _json.loads(row["full_claim_verdicts"])
        except Exception:
            row["full_claim_verdicts"] = None
    return row


def get_session(session_id: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return _deserialize_session(dict(row)) if row else None


def get_open_sessions_older_than(seconds: int) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE status = 'open' AND last_activity < ?",
            (cutoff,),
        ).fetchall()
    return [dict(row) for row in rows]


def update_session_verdict(
    session_id: str, verdict: str, verified_at: str,
    scope: str = "signature_only", verdicts_json: str | None = None,
) -> None:
    with get_connection() as conn:
        conn.execute(
            """UPDATE sessions
               SET auto_verdict = ?, auto_verified_at = ?, status = 'verified',
                   verification_scope = ?, full_claim_verdicts = ?
               WHERE session_id = ?""",
            (verdict, verified_at, scope, verdicts_json, session_id),
        )
        conn.commit()


def update_session_status(session_id: str, status: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE sessions SET status = ? WHERE session_id = ?",
            (status, session_id),
        )
        conn.commit()


def get_all_sessions(limit: int = 50) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY last_activity DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_deserialize_session(dict(row)) for row in rows]


# ── stats ─────────────────────────────────────────────────────────────────────

# ── alert rules ───────────────────────────────────────────────────────────────

def create_alert_rule(name: str, trigger: str, channel: str, config: str) -> dict:
    import uuid
    rule_id = str(uuid.uuid4())
    now = _now()
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO alert_rules (id, name, enabled, trigger, channel, config, created_at)
               VALUES (?, ?, 1, ?, ?, ?, ?)""",
            (rule_id, name, trigger, channel, config, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM alert_rules WHERE id = ?", (rule_id,)).fetchone()
    return dict(row)


def get_alert_rules() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM alert_rules ORDER BY created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def get_alert_rule(rule_id: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM alert_rules WHERE id = ?", (rule_id,)
        ).fetchone()
    return dict(row) if row else None


def update_alert_rule(rule_id: str, **kwargs) -> dict | None:
    allowed = {"name", "enabled", "trigger", "channel", "config"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if fields:
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [rule_id]
        with get_connection() as conn:
            conn.execute(f"UPDATE alert_rules SET {set_clause} WHERE id = ?", values)
            conn.commit()
    return get_alert_rule(rule_id)


def delete_alert_rule(rule_id: str) -> bool:
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM alert_rules WHERE id = ?", (rule_id,))
        conn.commit()
    return cursor.rowcount > 0


def get_enabled_rules_for_verdict(verdict: str) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM alert_rules WHERE enabled = 1 AND (trigger = ? OR trigger = 'ANY')",
            (verdict,),
        ).fetchall()
    return [dict(row) for row in rows]


def has_delivered(rule_id: str, session_id: str, receipt_id: str, verdict: str) -> bool:
    """Whether this exact (rule, session, receipt, verdict) event already delivered
    successfully — used to dedup across auto_verify/verify/verify-claim call paths."""
    with get_connection() as conn:
        row = conn.execute(
            """SELECT 1 FROM alert_deliveries
               WHERE rule_id = ? AND session_id = ? AND receipt_id = ? AND verdict = ?
                 AND status = 'sent'""",
            (rule_id, session_id, receipt_id, verdict),
        ).fetchone()
    return row is not None


def record_alert_delivery(
    rule_id: str, session_id: str, receipt_id: str, verdict: str,
    status: str, error: str | None = None,
) -> None:
    import uuid
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO alert_deliveries
               (id, rule_id, session_id, receipt_id, verdict, status, error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), rule_id, session_id, receipt_id, verdict, status, error, _now()),
        )
        conn.commit()


def get_tool_stats() -> list[dict]:
    """Per-tool call counts, error counts, and verdict breakdown, busiest first."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT tool_name,
                   COUNT(*)                                  AS calls,
                   SUM(status = 'error')                     AS errors,
                   SUM(verdict = 'VERIFIED')                 AS verified,
                   SUM(verdict = 'CONTRADICTED')             AS contradicted,
                   SUM(verdict = 'TAMPERED')                 AS tampered,
                   MAX(timestamp)                            AS last_seen
            FROM receipts
            GROUP BY tool_name
            ORDER BY calls DESC, tool_name ASC
        """).fetchall()
    return [dict(row) for row in rows]


def get_alert_deliveries(limit: int = 50, rule_id: str | None = None) -> list[dict]:
    """Recent alert delivery attempts (sent and failed), newest first."""
    sql = """SELECT d.*, r.name AS rule_name, r.channel
             FROM alert_deliveries d LEFT JOIN alert_rules r ON r.id = d.rule_id"""
    params: list = []
    if rule_id:
        sql += " WHERE d.rule_id = ?"
        params.append(rule_id)
    sql += " ORDER BY d.created_at DESC LIMIT ?"
    params.append(limit)
    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_stats() -> dict:
    with get_connection() as conn:
        total_receipts    = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        verified_receipts = conn.execute("SELECT COUNT(*) FROM receipts WHERE verdict = 'VERIFIED'").fetchone()[0]
        successful_calls  = conn.execute("SELECT COUNT(*) FROM receipts WHERE status = 'success'").fetchone()[0]
        tamper_alerts     = conn.execute("SELECT COUNT(*) FROM receipts WHERE verdict = 'TAMPERED'").fetchone()[0]
        total_sessions    = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        open_sessions     = conn.execute("SELECT COUNT(*) FROM sessions WHERE status = 'open'").fetchone()[0]
        verified_sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE status = 'verified'").fetchone()[0]
        failed_sessions   = conn.execute("SELECT COUNT(*) FROM sessions WHERE status = 'failed'").fetchone()[0]
    return {
        # receipt-level counts
        "total_receipts":    total_receipts,
        "verified":          verified_receipts,   # verdict='VERIFIED' (claim verified)
        "successful_calls":  successful_calls,    # status='success' (tool executed without error)
        "tamper_alerts":     tamper_alerts,
        "sessions":          total_sessions,
        # new session-level keys
        "total_sessions":    total_sessions,
        "open_sessions":     open_sessions,
        "verified_sessions": verified_sessions,
        "failed_sessions":   failed_sessions,
    }
