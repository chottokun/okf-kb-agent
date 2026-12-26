# Security Policy

## Supported versions

Only the latest release on the `main` branch is supported with security
fixes.

## Reporting a vulnerability

Please do not open a public issue for security problems. Instead, use
GitHub's private vulnerability reporting for this repository
(Security tab -> "Report a vulnerability"), or contact the maintainer
through GitHub. Include a description, affected version or commit, and a
minimal reproduction if possible. You should receive an acknowledgement
within a few days.

## Scope notes

- Credentials (EPO OPS, USPTO, MCP bearer tokens, embedding/Qdrant API
  keys) are read from environment variables or gitignored `.secrets/`
  files and must never be committed. CI runs a public-release guard over
  tracked files, but it is pattern-based and cannot prove the absence of
  novel secret formats.
- The MCP HTTP transport binds to loopback by default and requires a
  bearer token for off-loopback use. It does not implement OAuth,
  multi-session SSE, audit logging, or rate limiting; do not expose it
  directly to untrusted networks.
- `okf verify-source` fetches operator-supplied URLs. Treat untrusted
  URL lists with the same care as any server-side fetch: run it in an
  environment where outbound access to internal services is acceptable,
  or restrict egress at the network layer.
- Raw EPO OPS responses and real patent full text are subject to the EPO
  OPS terms; do not commit them to public repositories.
