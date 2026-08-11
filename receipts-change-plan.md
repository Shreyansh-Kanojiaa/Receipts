# Receipts — Change Plan

Reviewed against `github.com/Shreyansh-Kanojiaa/receipts` @ main (39 commits), August 2026.

---

## 0. The one-line summary

The repo header claims: *"Generate cryptographic receipts and prove what actually happened."*

Right now that claim holds against **the agent** and fails against **the operator**. Everything in P0 exists to close that gap. Nothing else in this document matters until P0 is done.

---

## 1. What's already right (don't break these)

Worth stating explicitly, because the changes below are invasive and you should know what to protect:

- **The MCP proxy interception model is correct.** Sitting between the agent and the upstream server, capturing the *real* output rather than trusting the agent's report, is the right architecture. Most competitors log what the agent says happened.
- **`unclaimed_receipt_ids` is a genuinely original idea.** An agent that hides tool calls it made has not reported truthfully, and collapsing that to `CONTRADICTED` is the correct verdict. I did not find this completeness check in any competing product. Keep it, name it, document it prominently — this is a differentiator you're currently burying in a subsection.
- **Fail-open on the record path.** "The real result is ALWAYS returned to the agent, even if receipting fails" is the right call. A verification layer that breaks the agent when it goes down will be uninstalled within a day.
- **The verdict taxonomy** (`VERIFIED` / `CONTRADICTED` / `UNVERIFIED` / `TAMPERED`) is clean and the `full_claim` guard against re-running is a subtle correctness detail most people would get wrong.
- **Role hierarchy and hashed API keys.** Fine as-is for the operator-facing surface.

---

## 2. P0 — Make the central claim true

These four changes are one coherent unit. Half of them is worse than none, because a partial fix produces a document that *looks* like evidence and isn't.

### 2.1 Replace HMAC-SHA256 with Ed25519

**Current state:** `signer.py` computes HMAC-SHA256 over canonical fields using `RECEIPT_SECRET`, a shared symmetric key held by the backend.

**Why this fails:** HMAC proves *someone who holds the secret* produced this record. Verification requires the same secret that permits forgery. Therefore:

- An auditor cannot verify without being given forge capability.
- The backend operator can fabricate or rewrite any receipt retroactively and it will verify perfectly.
- There is no non-repudiation. The signature is an integrity checksum, not evidence.

**Change:**

- Ed25519 keypair. Private key held by the **signer** (see 2.2). Public key published.
- Add to the receipt schema: `sig_alg` (`"ed25519"`), `key_id` (for rotation), `schema_version`.
- Expose `GET /pubkey` (unauthenticated) returning the current and previously-retired public keys with their `key_id`s.
- Keep the existing canonical serialisation (`json.dumps(sort_keys=True)`) — it's fine — but **freeze and document it as a spec**, because verifiers written by other people must reproduce it byte-for-byte. Write it down in `docs/RECEIPT_FORMAT.md` with test vectors.
- Do not maintain an HMAC compatibility path. Bump `schema_version` and let old receipts be old.

**Test to add:** a test that constructs a receipt, flips one byte of the payload, and asserts verification fails. And a test that asserts a receipt signed with key A does not verify under key B.

### 2.2 Move signing from the backend to the proxy

This is the largest architectural change in this document and the one that actually matters.

**Current flow:**

```
proxy --POST /tools/record--> backend signs --> SQLite
```

The backend holds the key. The backend is run by the operator. The operator is the party an auditor does not trust. So the signature attests to nothing an auditor cares about.

**Target flow:**

```
proxy signs --POST /tools/record--> backend stores (dumb) --> SQLite
```

The backend becomes an append-only store that **cannot forge** because it never holds a private key. This is the whole ballgame — it is what converts your product from "a log with a checksum" into "evidence."

**Implications you need to think through:**

- The proxy runs on the agent's host. Key material now lives there. That's correct (the signer should be closest to the observed event) but you need a key provisioning story: file-based to start, HSM/KMS/TPM later, SPIFFE SVID eventually (see P2).
- `/tools/record` must **reject unsigned or invalid-signature submissions** rather than signing them itself. The endpoint changes meaning from "sign this" to "store this signed thing."
- `signer.py` splits: signing logic moves into a shared library importable by both `receipts_mcp/` and the verifier; the backend keeps only verification.
- The demo path (`/tools/call`, `ENABLE_DEMO_TOOLS`) needs its own ephemeral demo key so a fresh checkout still works. Make it loudly labelled as a demo key in the dashboard.

### 2.3 Chain the receipts

**Current state:** each receipt is individually signed. There is no link between them.

**Why this fails:** deleting a row from SQLite is undetectable. `unclaimed_receipt_ids` catches an *agent* omitting a call from its claim; it does nothing about an *operator* deleting the row from the store. Selective deletion is the most likely real-world attack on an audit log, and right now it leaves no trace.

**Change:**

- Add `seq` (monotonic per session) and `prev_hash` (hash of the previous receipt in that session) to the receipt payload, inside the signed region.
- Emit a signed genesis receipt on session creation, so an empty session is still attested.
- Emit a signed session-close record containing the final `seq` and final `prev_hash`.
- The verifier walks the chain and reports gaps. A missing `seq` is now a detectable deletion rather than an invisible one.

**Note on ordering:** since the proxy is single-process per session (`mcp-<hex>`), you get sequencing for free. Document that concurrent proxies must not share a session ID.

### 2.4 Ship a standalone offline verifier

**Current state:** verification lives at `POST /verify` and `GET /receipts/{id}/integrity` — backend endpoints, behind an API key, against the backend's own database.

**Why this fails:** asking the operator's server whether the operator's records are authentic is not verification. It's the operator asserting it again.

**Change:** a separate executable that takes a bundle file and a public key and exits 0 or non-zero, with **zero network access, zero API key, zero database, and no dependency on your backend running at all**.

```
receipts-verify bundle.json --pubkey receipts.pub
```

It must check, in order: every signature valid under the given key; chain intact with no `seq` gaps; `prev_hash` links consistent; session close record present and matching; report per-receipt and overall verdict.

**And a matching export:** `GET /receipts/export` currently emits CSV/JSON. Add a bundle format that is self-contained — receipts with signatures, the chain, the session close record, the `key_id`, and the format version. If the export can't be verified offline, the export is decorative.

**This is the demo that sells the project.** Export a bundle, hand it to someone, let them tamper with any field in a text editor, watch the verifier fail. That is a 30-second video and it is the entire pitch.

---

## 3. P1 — Log-level tamper evidence

Do these once P0 is shipped and verified working. They upgrade "you can detect tampering within a session" to "you can detect tampering across the whole ledger."

### 3.1 Merkle checkpoints

Periodically (per N receipts, or per interval) compute a Merkle tree head over all receipts and emit a **signed checkpoint** containing the tree size and root hash. Store checkpoints in their own table.

This gives you consistency proofs: an auditor holding an old checkpoint can verify the current log is an append-only extension of what they saw before. Without this, an operator can rewrite history between audits.

### 3.2 External anchoring (optional, high credibility-per-line-of-code)

Publish each checkpoint somewhere the operator doesn't control: commit the signed checkpoint to a public git repo, or submit to Sigstore Rekor. Two dozen lines of code, and it converts "trust our signed checkpoint" into "here is an independently timestamped commitment." For a regulated Indian buyer, being able to point at an external anchor is disproportionately persuasive.

### 3.3 Inclusion proofs

`GET /receipts/{id}/proof` returning the Merkle audit path, so a single receipt can be proven to belong to a specific published checkpoint without downloading the whole log.

---

## 4. P2 — Delegation provenance (the differentiated part)

This is the gap the research identified as genuinely unclaimed: NIST's non-repudiation requirement asks you to trace an agent action back to the non-human identity **and** the delegating human authority. Nothing mature in open source does the second half.

Do not start this before P0. Delegation chains built on forgeable signatures are theatre.

### 4.1 Bind a principal to the session

Sessions are currently `mcp-<hex>` with no notion of who initiated them. Add a `principal` to the session record and into every receipt's signed region.

Start deliberately unambitious: a configured identity string plus, optionally, an OIDC ID token whose claims get recorded and whose signature is verified. You do not need a full IAM system to be the first project that records *on whose behalf* an action was taken.

### 4.2 Record the delegation chain

For agent → sub-agent spawning, each hop appends a signed delegation assertion: parent identity, child identity, scope granted, expiry. The receipt carries the full chain. This is the multi-hop on-behalf-of problem that OAuth doesn't solve and that the academic HDP draft describes without implementing.

### 4.3 Record scope-in-force at decision time

Capture *what the agent was permitted to do at the moment of the call*, not just what it did. A receipt showing an action that was outside the scope in force is a far stronger finding than a receipt showing an action.

### 4.4 SPIFFE/SPIRE SVIDs as agent identity (later)

Replace the proxy's API key with an SVID as the agent's cryptographic identity. Do not build your own workload identity — SPIFFE is CNCF-graduated and free. Integrate, don't reinvent.

---

## 5. P3 — Distribution and credibility

These are not polish. For a trust tool, several of them are prerequisites to anyone adopting it at all.

### 5.1 Add a LICENSE file — this is currently blocking

I could not find a LICENSE in the repository. **Code with no license is legally unusable by anyone else.** No company will install it, no one will contribute, and it cannot be called open source. This is a five-minute fix that is currently costing you every potential adopter.

Use **Apache-2.0**, not MIT: the explicit patent grant matters for a security/compliance tool being evaluated by enterprise legal, and it's what the surrounding ecosystem (SPIFFE, Sigstore, OpenTelemetry) uses. Put it on the core and never move it — for a verifiability product, a later relicense would destroy the exact trust the product sells.

### 5.2 Write the threat model, and be honest in it

`docs/THREAT_MODEL.md`, linked from the README, stating plainly:

- What this protects against (agent misreporting; post-hoc record alteration; selective deletion).
- What it does **not** protect against (a compromised proxy host at the moment of signing; an agent that never routes through the proxy; upstream MCP servers that lie).
- The trust boundary diagram, showing which parties can and cannot forge.

Counterintuitively, publishing the limitations is what makes security people take a project seriously. A tool that claims to solve everything gets dismissed.

### 5.3 Rewrite the README to lead with the threat model

Current README opens with architecture and configuration tables. Those are reference material. Open instead with: the specific failure it catches, the 30-second tamper demo from 2.4, and what it doesn't cover. Move the env var tables to `docs/`.

### 5.4 `SECURITY.md`

Disclosure contact and policy. Table stakes for anything security-adjacent, and its absence is read as inexperience.

### 5.5 Publish the receipt format as a spec with test vectors

`docs/RECEIPT_FORMAT.md` with canonical serialisation rules and known-good vectors, so someone can write an independent verifier in another language. A format others can implement is a format that can become a standard; a format only your code understands is a product feature.

### 5.6 Postgres

`DATABASE_URL` is described as Postgres-ready but SQLite in practice. Finish it before anyone tries to run this for real, not after.

---

## 6. What to explicitly NOT build

You have a strong tendency to add surface area. Against 0 stars and 0 forks, every one of these is negative value right now:

- More dashboard views.
- More alert delivery channels (webhook/email/Slack is already more than enough).
- Multi-tenancy or org/team management.
- Any LLM-powered analysis feature.
- A hosted SaaS version.
- A rewrite of anything that currently works (see §7).

The repo has a dashboard, a reconciliation engine, three alert channels, Docker Compose, a test suite, and a published PyPI package — and zero users. The bottleneck is not features.

---

## 7. Should the backend move to Rust?

**Short answer: no for the backend, yes for the verifier, no for the proxy.**

### 7.1 Backend: stay on Python

The backend is I/O-bound CRUD over SQLite with a background sweep loop. FastAPI handles that comfortably at any volume you will see in the next two years. The honest reasons not to rewrite:

- **Zero user-visible benefit.** Nobody has ever declined to adopt an audit tool because its API server was written in Python.
- **Weeks of work for parity, not progress.** That's weeks not spent on §2, which is the work that actually makes the product true.
- **You'd rewrite the part you're about to gut anyway.** §2.2 turns the backend into a dumb append-only store. Rewriting it in Rust first, then deleting the signing logic from it, is wasted effort in a specific and avoidable way.
- **Rewrite-instead-of-ship is the exact failure mode you're already at risk of.** A Rust rewrite is a very satisfying way to spend three months without ever finding out whether anyone wants this.

### 7.2 Verifier: Rust is the right call

This is where Rust genuinely earns its place, and it's a real argument rather than a concession:

- **Distribution.** The verifier's whole value is that a third party runs it independently. A single static binary with no runtime beats "install Python 3.12, create a venv, pip install." An auditor on a locked-down corporate laptop can run a binary; they often cannot run pip.
- **Air-gapped environments.** Directly relevant to your Theseus/DPI Sentinel thesis and to Indian regulated buyers. A static binary is trivially transferable into an air-gapped network.
- **WASM.** Compile the same verifier to WASM and you get in-browser verification — drag a bundle onto a static web page, verify client-side, no server involved. That is an extremely strong demo for a trust product, and it is essentially free once the Rust verifier exists.
- **Scope is small.** Ed25519 verification, canonical JSON, hash chain walk, Merkle proof check. A few hundred lines with `ed25519-dalek` and `serde_json`. This is a genuinely achievable solo project, unlike a backend rewrite.
- **Independence is a feature.** A verifier written in a different language, from the spec rather than from the signing code, is a real cross-implementation check. If your Rust verifier and Python signer agree, the format spec is probably right.

Sequence it: get P0 working in Python first (including a rough Python verifier), freeze the format spec with test vectors, *then* write the Rust verifier against the spec. Not before — you'll be chasing a moving format.

### 7.3 Proxy: stay on Python

The MCP Python SDK is where the ecosystem is, `receipts-mcp` is already published to PyPI, and the proxy is not performance-sensitive. Moving it buys nothing and costs you the SDK.

### 7.4 The CV consideration, addressed directly

If part of the motivation is having Rust on your profile for SRE/infra roles — reasonable, and worth naming rather than pretending otherwise — the verifier gives you that. A cryptographic verification binary with WASM output is a *better* portfolio artifact than a CRUD API rewrite, and it costs a fraction of the time.

---

## 8. Suggested sequence

| Milestone | Contents | Rough scope |
|---|---|---|
| **M1 — Make it true** | 2.1 Ed25519, 2.2 signer moves to proxy, 2.3 chaining, 2.4 offline verifier + bundle export, 5.1 LICENSE | Weekend to two weeks |
| **M2 — Make it credible** | 5.2 threat model, 5.3 README rewrite, 5.4 SECURITY.md, 5.5 format spec + vectors, forgery tests | Few days |
| **M3 — Go find out if anyone cares** | Ship it. Show five people running agents against real infrastructure. Post the tamper demo. | Two weeks, no code |
| **M4 — Only if M3 says yes** | 3.x Merkle checkpoints + anchoring, 7.2 Rust verifier | Weeks |
| **M5 — The differentiator** | 4.x delegation provenance, SPIFFE integration | Months |

**M3 is not optional and cannot be skipped.** If nobody engages after M2, the correct response is to learn that in two weeks rather than after building M4 and M5. The technical work in M4/M5 is genuinely interesting and genuinely unclaimed — but "unclaimed" and "wanted" are different things, and only M3 tells you which one you're looking at.

---

## 9. Open questions worth deciding before M1

1. **Where does the proxy's private key live?** File on disk is fine for v1, but decide now whether the v2 story is OS keychain, TPM, KMS, or SPIFFE — it affects the key provisioning API you write.
2. **Key rotation semantics.** Old receipts must stay verifiable after rotation. `key_id` + a published retired-key list handles this, but decide the retention policy.
3. **What happens when the backend rejects a signed receipt?** Fail-open on the tool result is correct, but the proxy should locally spool rejected receipts rather than dropping them, or an outage becomes a silent gap in the chain.
4. **Is the session the right unit of chaining, or should there be one global chain?** Per-session is simpler and matches your model; a global chain is stronger against cross-session deletion. Merkle checkpoints (3.1) largely solve this, so per-session chaining plus global checkpoints is probably the right answer.
