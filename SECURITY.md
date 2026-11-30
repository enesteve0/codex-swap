# Security

Codex Swap handles ChatGPT sign-ins. It reads and writes the codex-multi-auth
account pool, which holds refresh tokens, and talks to OpenAI's sign-in and
ChatGPT endpoints on your behalf.

## Reporting a vulnerability

Report security problems privately: on this repository's **Security** tab,
choose **Report a vulnerability**. Please do not open a public issue for them.

Never paste tokens, Codex's `auth.json`, the account pool file, an export file
or a log with account details into an issue, a pull request or a report.

## Supported versions

Codex Swap is in pre-release. Fixes go to the latest commit on `master`;
`coswap upgrade` moves a GitHub install there.

`compat/` pins codex-multi-auth 2.26.2 and its npm dependencies as a test
oracle: the test suite runs it to check compatibility, it is installed with
`--ignore-scripts`, and none of it ships in the package. Advisories against
those pinned versions do not reach Codex Swap's users; the pin moves only with
the compatibility baseline.

## What Codex Swap stores and sends

- **Saved logins** live in the codex-multi-auth account pool
  (`~/.codex/multi-auth/openai-codex-accounts.json` by default;
  `CODEX_MULTI_AUTH_DIR` moves it). Codex Swap changes it only under
  codex-multi-auth's lock protocol. It never writes Codex's own `auth.json` and
  never copies that login into the pool.
- **Its own files** (`~/.codex-swap`, or `$XDG_DATA_HOME/codex-swap` on Linux)
  hold settings, aliases, the usage cache, the auto-switch state, the session
  registry and a log. They are written with owner-only permissions and hold no
  tokens.
- **Export files** (`coswap export`) contain refresh tokens in plain text and
  are written with owner-only permissions. Keep them private or encrypt them.
- **Network:** `auth.openai.com` for sign-in and token refresh, and
  `chatgpt.com/backend-api` for usage readings and, through `coswap run`'s
  loopback router, Codex's requests. There is no telemetry and no update
  check.
