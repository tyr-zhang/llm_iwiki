# Security Policy

[English](SECURITY.md) · [简体中文](SECURITY.zh-CN.md)

### Supported versions

| Version | Supported |
|---|---|
| 0.1.x | Yes |
| < 0.1 | No |

iwiki is pre-1.0. Security fixes land on the latest minor version only.

### Reporting a vulnerability

**Do not open a public issue for a security problem.**

Report it privately through GitHub's private vulnerability reporting: open the
repository's **Security** tab and choose **Report a vulnerability**. Include:

- the affected version or commit,
- the steps to reproduce, ideally with a minimal source file,
- what an attacker gains, and what they need to have access to,
- any suggested fix, if you have one.

We aim to acknowledge a report within 7 days and to agree a disclosure timeline
with you. We will credit you in the release notes unless you prefer otherwise.

### What is in scope

iwiki's threat model treats source material as untrusted. The following are
security issues:

- **Knowledge poisoning that bypasses the defences**: a source that gets a false
  or injected claim into a page without passing the citation, screening, or
  approval checks.
- **Path escape**: any way to read or write outside the knowledge base directory,
  including through symlinks or encoded paths.
- **Authentication bypass** on the web API when `--token` is set.
- **Secret exposure**: API keys written to disk, logs, traces, commits, or
  responses.
- **Outbound data leakage**: knowledge base content sent to a third party, for
  example through hosted tracing or external assets.
- **Write access to `raw/` or `schema/`** by an agent.

Out of scope: the content a language model generates when the model itself is
misbehaving but every mechanical check holds; denial of service that needs a
malicious operator; findings in third-party dependencies that have no reachable
path in iwiki (please report those upstream).

### Operating securely

- Keep the web app on `127.0.0.1`. If you must expose it, set `--token` to a long
  random value and put it behind TLS.
- Keep credentials in the environment or a secrets manager, never in
  `iwiki.toml`.
- Review ingest plans before approving; a routine plan is low risk, but a
  whole-page rewrite is not.
