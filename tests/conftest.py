"""Shared test setup: import paths and a stand-in for the signing proxy.

Since signing moved out of the backend, most backend tests need something that behaves
like the MCP proxy — holds a private key, tracks a session's chain head, and produces
signed receipts. FakeProxy is that, without needing a real MCP session.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

import pytest  # noqa: E402

from receipts_core import keys as K  # noqa: E402
from receipts_core import receipt as R  # noqa: E402


class FakeProxy:
    """A signer the backend has no key for — exactly the production arrangement."""

    def __init__(self, label: str = "test proxy"):
        self.private, public = K.generate_keypair()
        self.key_id = K.key_id(public)
        self.public_key = K.encode_public(public)
        self.label = label
        self._heads: dict[str, tuple[int, str]] = {}

    def register(self) -> None:
        """Register the public key so the backend will accept this signer's receipts."""
        import database

        database.register_signing_key(self.key_id, self.public_key, self.label)

    def genesis(self, session_id: str) -> dict:
        record = R.build_chain_record(
            "genesis", session_id, 0, R.GENESIS_PREV_HASH, self.key_id, self.private
        )
        self._heads[session_id] = (0, record["record_hash"])
        return record

    def receipt(
        self,
        session_id: str,
        tool_name: str = "write_file",
        tool_input: dict | None = None,
        tool_output: dict | None = None,
        status: str = "success",
    ) -> dict:
        seq, prev_hash = self._heads.get(session_id, (0, R.GENESIS_PREV_HASH))
        tool_input = {"path": "/tmp/out.txt"} if tool_input is None else tool_input
        tool_output = {"status": "written"} if tool_output is None else tool_output
        receipt = R.build_receipt(
            session_id, tool_name, tool_input, tool_output, status,
            seq=seq + 1, prev_hash=prev_hash,
            key_id=self.key_id, private_key=self.private,
        )
        receipt["tool_input"] = tool_input
        receipt["tool_output"] = tool_output
        self._heads[session_id] = (receipt["seq"], receipt["receipt_hash"])
        return receipt

    def close(self, session_id: str, receipt_count: int) -> dict:
        seq, prev_hash = self._heads[session_id]
        return R.build_chain_record(
            "close", session_id, seq + 1, prev_hash, self.key_id, self.private,
            receipt_count=receipt_count,
        )

    @staticmethod
    def body(record: dict) -> dict:
        """A built record as a request body — derived hashes are recomputed server-side."""
        return {k: v for k, v in record.items() if k not in ("receipt_hash", "record_hash")}


@pytest.fixture
def proxy() -> FakeProxy:
    return FakeProxy()
