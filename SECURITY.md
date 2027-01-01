# Security

## Reporting a vulnerability

Please **don't** open a public issue for a security problem.

Report it privately through GitHub: on this repository's **Security** tab, choose **Report a
vulnerability**. Include what's affected (version or commit), how to reproduce
it, and what an attacker could do with it.

We aim to acknowledge a report within 5 business days, and will tell you when a fix is released.

## What's in scope

- The Proposal Store : its buyer API, MCP tools, admin API, console and the
  checks it applies (who may see, hold or buy a proposal; idempotent commitments; request limits).
- The adapters and modules in this repository.

Systems this code connects to (an ad server, an SSP's Deals API, the Agent Registry) are out of
scope here; report problems in those to their owners.

## Running a store safely

- Keep `.env`, keys and ad server credentials out of version control and readable only by the
  store's user.
- Give each buyer, route and operator its own key, and revoke keys you no longer use.
- Put the store behind HTTPS.
- Leave the request limit on (`PROPOSAL_STORE_RATE_LIMIT`), once your version has it.
