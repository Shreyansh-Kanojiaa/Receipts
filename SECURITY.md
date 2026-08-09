# Security Policy

## Supported versions

Receipts is pre-1.0. Only the latest commit on `main` and the latest release of the
`receipts-mcp` package on PyPI receive security fixes.

| Version | Supported |
| --- | --- |
| `main` / latest PyPI release | yes |
| anything older | no |

## Reporting a vulnerability

Email **shreyanshkanojia104@gmail.com** with `[receipts security]` in the subject.
Please do not open a public issue for an unfixed vulnerability.

Include what you have: affected component (backend, MCP proxy, dashboard), version or
commit, reproduction steps, and impact.

Expect an acknowledgement within 3 working days and an assessment within 10. If a fix
is warranted you will be credited in the release notes unless you'd rather not be.
Please give 90 days before public disclosure, or less by agreement if a fix ships sooner.

## Scope

In scope:

- Signature forgery, or any path that lets a receipt verify when its contents changed.
- Anything that lets a tool call go unrecorded, or a recorded receipt be altered or
  deleted without detection.
- Authentication and authorisation flaws in the backend API (role escalation, API key
  leakage, bypassing revocation).
- Secret exposure — signing keys, alert channel credentials, API keys — in responses,
  logs, exports, or the frontend bundle.

Known limitations, not vulnerabilities:

- A compromised host running the MCP proxy can sign whatever it likes. Receipts attests
  what the proxy observed; it cannot attest to a proxy that has been subverted.
- An agent that never routes through the proxy produces no receipts at all. Receipts
  records the calls it sees; it does not enforce that all calls go through it.
- An upstream MCP server that returns false results produces a truthful receipt of a
  false result.
- The demo path (`ENABLE_DEMO_TOOLS`, `/tools/call`, `/demo/run`) executes mock tools
  in the backend and is not intended for production use.
