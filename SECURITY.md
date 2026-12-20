# Security Policy

Soil runs on loopback (`127.0.0.1`, `localhost`, or `::1`) by default.

## Key protections
- Soil stores SHA-256 hashes of agent tokens in SQLite. Raw tokens are shown once when you create an agent.
- Soil blocks secret-like strings from memory keys, text, and source notes before write.
- Soil does not log credentials or memory text to stdout or stderr.
- Soil separates `reader` and `collaborator` seats and checks room membership on every request.
- Soil limits each agent to 200 save revisions per UTC day.

## Report a problem
Open a private security advisory on GitHub or email `security@bloomsystems.net` with steps to reproduce.
Do not post live tokens or private databases in public issues.
