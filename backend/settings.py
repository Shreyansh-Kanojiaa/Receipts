"""Central configuration for the Receipts backend.

Every tunable that used to be a hardcoded literal (the DB path, CORS origins, the
session-timeout intervals) is read from the environment here, so the same image can run
in dev, CI, and production without code changes.

There is no signing secret any more. Receipts are signed with an Ed25519 private key
held by the MCP proxy, which this process never sees; the backend only verifies against
registered public keys. The single exception is the demo key at ``DEMO_KEY_PATH``, used
by the in-process mock tools and generated on first use.

Env vars are read un-prefixed by field name (uppercased): ``ENVIRONMENT``,
``DATABASE_URL``, ``CORS_ORIGINS``, ``API_KEYS``, etc.
"""
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── environment ──────────────────────────────────────────────────────────
    # "development" | "production". Drives secret fail-fast and CORS defaults.
    # A Literal so a typo (e.g. "prod") fails fast at startup instead of silently
    # falling back to the insecure dev signing key in what is really production.
    environment: Literal["development", "production"] = "development"

    # ── signing ──────────────────────────────────────────────────────────────
    # The demo keypair used by /tools/call and /demo/run, which run mock tools in
    # this process and so have no proxy to sign for them. Created on first use;
    # never created at all when ENABLE_DEMO_TOOLS is false. Relative paths resolve
    # against backend/ so the default lands next to the database.
    demo_key_path: str = "demo_signing_key.pem"

    # ── storage ──────────────────────────────────────────────────────────────
    # SQLAlchemy-style URL so a Postgres DSN can slot in later. Today only the
    # sqlite:/// form is honored (parsed into a filesystem path in database.py).
    database_url: str = "sqlite:///./receipts.db"

    # ── http / cors ──────────────────────────────────────────────────────────
    # Comma-separated origins, or "*" for dev. Locked down via env in production.
    cors_origins: str = "*"

    # ── auth ─────────────────────────────────────────────────────────────────
    # Bootstrap API keys: comma-separated "label:role:rawkey" entries. Seeded
    # into the api_keys table on first startup if the table is empty.
    api_keys: str = ""

    # ── behavior ─────────────────────────────────────────────────────────────
    enable_demo_tools: bool = True
    inactivity_timeout_seconds: int = 30
    checker_interval_seconds: int = 10

    # ── ops ──────────────────────────────────────────────────────────────────
    log_level: str = "INFO"
    log_json: bool = True
    rate_limit: str = "120/minute"

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() == "production"

    @property
    def cors_origin_list(self) -> list[str]:
        raw = self.cors_origins.strip()
        if raw == "*":
            return ["*"]
        return [o.strip() for o in raw.split(",") if o.strip()]

    @property
    def resolved_demo_key_path(self) -> Path:
        path = Path(self.demo_key_path).expanduser()
        return path if path.is_absolute() else Path(__file__).parent / path


@lru_cache
def get_settings() -> Settings:
    return Settings()
