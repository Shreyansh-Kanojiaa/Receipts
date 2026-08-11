# Receipts format specification — schema version 2

This document is the contract. `receipts_core/` is one implementation of it, not the
definition. Anyone should be able to write an independent verifier in another language
from this page plus [`tests/fixtures/vectors.json`](../tests/fixtures/vectors.json).

A format only one codebase understands is a product feature. A format others can
implement is a format that can become a standard. That distinction is the reason this
file exists and the reason the serialisation rules below are frozen.

- **Signature algorithm:** Ed25519 (RFC 8032), pure, no prehashing.
- **Hash:** SHA-256.
- **Encoding:** signatures and public keys are Base64 (RFC 4648 §4, with padding).
  Hashes are lowercase hex.
- **Schema version:** `2`. Version 1 was HMAC-SHA256 with a shared secret and is not
  verifiable — see [Migration](#migration-from-schema-version-1).

---

## 1. Canonical serialisation

Every signature and every hash is computed over the same byte-level form:

```
json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
```

Concretely:

- Object keys sorted by Unicode code point, ascending.
- No whitespace anywhere — `,` and `:` separators, nothing else.
- UTF-8 output.
- Python's `json` defaults apply: non-ASCII is `\uXXXX`-escaped (`ensure_ascii=True`),
  and `/` is **not** escaped.
- Integers serialise without a decimal point. No float appears in any signed region.

Implementations in other languages must reproduce these bytes exactly. The
`canonical_examples` entry in the vectors file gives a full expected byte string to
check against.

## 2. The signed region

A signature never covers a whole record — it covers a fixed projection of it, called the
signed region. Fields outside the region (`signature`, `receipt_hash`, `tool_input`,
`tool_output`, `verdict`) are not signed and must never be trusted on their own.

**Receipts** — exactly these twelve fields:

| Field | Type | Notes |
| --- | --- | --- |
| `schema_version` | int | `2` |
| `id` | string | UUIDv4 |
| `session_id` | string | groups one agent session |
| `seq` | int | position in the chain, `1..N` |
| `prev_hash` | string | hex; hash of the preceding record's signed region |
| `tool_name` | string | as exposed to the agent, e.g. `github__create_issue` |
| `timestamp` | string | ISO 8601 with offset, from the signer's clock |
| `input_hash` | string | hex; SHA-256 over canonical `tool_input` |
| `output_hash` | string | hex; SHA-256 over canonical `tool_output` |
| `status` | string | `success` or `error` |
| `key_id` | string | first 16 hex of SHA-256 over the raw 32-byte public key |
| `sig_alg` | string | `ed25519` |

**Genesis and close records** — exactly these nine fields:

| Field | Type | Notes |
| --- | --- | --- |
| `schema_version` | int | `2` |
| `kind` | string | `genesis` or `close` |
| `session_id` | string | |
| `seq` | int | `0` for genesis, `N+1` for close |
| `prev_hash` | string | 64 zeros for genesis; final receipt's hash for close |
| `timestamp` | string | ISO 8601 with offset |
| `receipt_count` | int | `0` for genesis; `N` for close |
| `key_id` | string | |
| `sig_alg` | string | `ed25519` |

`key_id` and `sig_alg` are **inside** the signed region deliberately. Outside it, an
attacker could re-point a valid signature at a different key, or downgrade `sig_alg`,
and verification would still pass.

## 3. Signing and hashing

```
signed_bytes = canonical({field: record[field] for field in SIGNED_REGION})
signature    = base64(Ed25519_sign(private_key, signed_bytes))
record_hash  = hex(sha256(signed_bytes))
```

`record_hash` (called `receipt_hash` on receipts) is what the *next* record's
`prev_hash` points at. It is derived, so it is not itself signed — recompute it, never
trust the stored value.

`key_id = hex(sha256(raw_public_key_bytes))[:16]`. It is derived from the key rather
than assigned, so two parties naming the same key always agree, and a `key_id` can never
be re-pointed at different key material.

## 4. The chain

One chain per session:

```
genesis (seq 0, prev_hash = 64 zeros)
  └── receipt seq 1  (prev_hash = hash(genesis))
        └── receipt seq 2  (prev_hash = hash(receipt 1))
              └── ...
                    └── close (seq N+1, prev_hash = hash(receipt N), receipt_count = N)
```

- **Genesis** exists so a session with zero tool calls is still attested. Without it,
  "the agent called nothing" and "someone deleted every receipt" are indistinguishable.
- **Close** pins the final `seq` and `prev_hash`, so truncating the tail of a chain is
  detectable rather than invisible.
- A session with no receipts is valid: genesis at seq 0, close at seq 1 with
  `receipt_count` 0 and `prev_hash` equal to the genesis hash.

A verifier must report, as distinct findings:

1. any signature that does not verify under the expected key;
2. any missing `seq` (a gap — this is what a deleted row looks like);
3. any `prev_hash` that does not match its predecessor;
4. a missing genesis or close record (a session still in progress has no close record
   yet, and its absence is only a finding once the session has ended — an exported
   bundle is always of an ended session and always requires one);
5. a `close.receipt_count` that disagrees with the receipts present.

**Ordering.** Sequence numbers are assigned by the signer, and the MCP proxy runs one
process per session ID. Two proxies must never share a session ID — there is no
cross-process coordination and the result would be duplicate `seq` values.

**The store does not enforce continuity.** The backend verifies signatures on write and
rejects what does not verify, but it accepts a receipt whose `seq` is not contiguous —
otherwise the store would become the chain authority, which is exactly the role this
design removes from it. Gaps are a verifier finding, not a write error.

## 5. Payloads

`tool_input` and `tool_output` are outside the signed region; only their hashes are
signed. Two consequences:

- A receipt verifies fully **without** the payloads, which is why an export can redact
  them and still be independently checkable.
- When payloads *are* present, a verifier must re-hash them and compare against
  `input_hash` / `output_hash`. Editing a stored payload while leaving the hash fields
  alone passes signature verification and is caught only by this check.

## 6. Test vectors

[`tests/fixtures/vectors.json`](../tests/fixtures/vectors.json) contains a complete
session — genesis, two receipts, close — signed with a fixed key.

> The private key seed is `bytes(range(32))`. It is published here on purpose so the
> vectors are reproducible. It must never sign anything real.

| | |
| --- | --- |
| private key seed (base64) | `AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=` |
| public key (base64) | `A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=` |
| `key_id` | `56475aa75463474c` |

Canonical bytes of receipt `seq=1`'s signed region:

```
{"id":"00000000-0000-4000-8000-000000000001","input_hash":"4384d0b7ea0b67ddd6163eed6eaa53b01de013406d3ead7e955745ec4fea4e3e","key_id":"56475aa75463474c","output_hash":"9d36154060bb594c9dc79524081a4ff48c86c8019a4aee2bd97d05e2d02d2672","prev_hash":"26df1fbe297866528bd5d45e0ab8d612a7a7cb0f09599e86e8887ca685c375a7","schema_version":2,"seq":1,"session_id":"mcp-000000000001","sig_alg":"ed25519","status":"success","timestamp":"2026-01-01T00:00:01+00:00","tool_name":"write_file"}
```

Expected results:

| Record | hash | signature |
| --- | --- | --- |
| genesis | `26df1fbe29786652…85c375a7` | `1lelUk2Y/Svo0vygCRAx5KX+n7qPjk1E6C6fBw+xDCsmdSRJnfe0i+C7ItCHkGvfTDCOrdGyRNBlOYAAwNzDBQ==` |
| receipt seq 1 | `34a8b1cf2ff350e5…aa09ad31` | `oJyWgznmN1Sy2BptdWDEr6Xl0ctdf6keTqnVWqpX3RPWQQBNcKh7BuoOXFZds/Fb09KoJA1e7TgcynPTwU+7DA==` |
| receipt seq 2 | `1a0d96ae1ef694e8…e1c9f080` | `0G8oTMubBRj59ac4EKKe17L88iKixVxOImKqFAD0uuP1GMRQC8poYVrT7t7TrJWr0JFRVxnsLegoAeneNSOUDA==` |
| close | `f3cccfb6ffc9ee74…b83864e0` | `Xx1pNp/h1wk7WX8HDiRXemYqR3R7DJ2wLCP4G58/8prp2Gpvg2e7kUZ/Bo8dDRsBXYfhTdEKWrVXW30z38EQCQ==` |

Full values, including the payloads the hashes are taken over, are in the vectors file.
`tests/test_signing.py` asserts this implementation reproduces every one of them; an
independent implementation should do the same.

Ed25519 signatures are deterministic, so a correct implementation produces these exact
signature bytes — not merely signatures that verify.

## 7. Migration from schema version 1

Version 1 signed a subset of these fields with HMAC-SHA256 under a shared
`RECEIPT_SECRET`. Verifying required the key that could forge, so a v1 receipt is an
integrity checksum and not evidence. There is no compatibility path and none is planned:
v1 rows are moved to a `receipts_v1` table, kept, and not served by any verification
endpoint.

## 8. Changing this document

Any change to the canonical serialisation, the signed-region field sets, or the chain
rules invalidates every existing signature. Such a change requires a `SCHEMA_VERSION`
bump and a new set of vectors. Adding a field to a signed region is such a change.
