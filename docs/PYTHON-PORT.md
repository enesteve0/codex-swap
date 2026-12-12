# Python port plan

Codex Swap is being rewritten in pure Python, following Claude Swap's
conventions, without the codex-multi-auth runtime dependency. The
TypeScript implementation on `master` stays the behavioral reference until
the Python version reaches parity.

## Why this is a large change

The TypeScript app is about 840 lines. It delegates three hard parts to
codex-multi-auth (about 79k lines of JavaScript): ChatGPT sign-in, the
shared account pool with its cross-process lock, and the routing proxy that
switches accounts between turns. A Python version must own all three.

People may keep running codex-multi-auth's own router (including vendored
copies) against the same pool. The Python app therefore uses the exact pool
file format and lock protocol, with no migration, and codex-multi-auth stays
in the repository only as a test oracle.

| Area | Python lines (est.) |
|---|---|
| Storage, lock, sign-in | 1,400-1,800 |
| TUI and CLI | ~1,000-1,500 |
| Phase 2 launcher and proxy (essential subset) | 1,500-3,000 |
| **Total** | **~4-6k, plus tests** |

## Verified before starting (2026-11-28)

- Python's stdlib `urllib` and aiohttp 3.14.5 both receive normal JSON
  responses from the read-only usage endpoint. codex-multi-auth's fetch
  wrapper adds no extra headers.
- codex-multi-auth's router re-reads `pinnedAccountIndex` and
  `affinityGeneration` from the pool on every request, so pins written by
  Python steer running router sessions.
- Codex 0.172 sends its own bearer token and `chatgpt-account-id` to the
  configured `openai_base_url`, and, before any prompt, runs
  workspace-routing discovery against `chatgpt_base_url`
  (`/wham/accounts/check`, with a per-workspace `backend_origin`).

## Phase 0 gate result (2026-11-28): go

Real Codex 0.172 was launched from a temporary Codex home with only
`openai_base_url` pointed at a logging stub. The stub answered every model
request, so no model request reached OpenAI.

- **Transport:** Codex first opens a WebSocket on `GET /responses`
  (`OpenAI-Beta: responses_websockets=2026-02-06`). After an HTTP 426 it
  falls back to `POST /responses` with SSE and renders the streamed reply.
  The proxy answers WebSocket upgrades with 426, so no WebSocket gateway is
  needed.
- **Request bodies are zstd-compressed** (`Content-Encoding: zstd`,
  30-190 KB) with `stream: true` and `store: false`. The proxy must decode
  zstd: stdlib `compression.zstd` on Python 3.14+, `backports.zstd` below.
- **503 is retried hard:** about 30 attempts in 25 seconds, same body. A
  usage-limit 429 was sent once and not retried. The proxy therefore answers
  "no eligible account" and "pinned account unavailable" with a 429 error
  body, never a 503.
- **Background requests:** Codex also sends requests on small models (for
  example `gpt-5.6-luna`), so routing must not assume one model per session.
- **Not captured:** how Codex renders a usage-limit 429 on the main turn
  (the 429 landed on a background request). A Phase 2 test covers it.

## Package layout (src/codex_swap/)
Mirrors Claude Swap's conventions:
- hatchling build, `requires-python>=3.12`, uv with a committed lock
- distribution name `codex-swap-tui` (`codex-swap` is taken on PyPI), commands
  `codex-swap` and the short alias `coswap` (Claude Swap's `cswap` is taken)
- Phase 1 dependencies: `textual>=8.2.8,<9`, `truststore`, and `psutil` (Windows
  only)

| Module | Responsibility | Ported from |
|---|---|---|
| `cli.py` | argparse; same commands, flags, messages, exit codes and JSON shapes as docs/USAGE.md and `list/status --json` | `src/cli.tsx` |
| `model.py` | rows, ref/key, health, selectRow, mutate, placeWindows, clean (pure) | `src/model.ts` |
| `pool/paths.py` | pool dir probing | upstream `runtime-paths.js:176-211` |
| `pool/schema.py` | V3 normalize, 4-tier dedupe, V1 migration, serialization rules (omit keys, never null, int ms, 2-space) | `storage.js:1352-1470`, `schemas.js` |
| `pool/lock.py` | `<path>.write-lock` directory protocol (owner file, rename publish, dead-owner recovery, backoff) | `storage/file-lock.js` |
| `pool/store.py` | in-lock read (`.reset-intent`, WAL only on ENOENT, `.pending-auth.json` overlay, fail closed) → mutate → WAL → temp → rename → cleanup; `.bak` rotation | `storage.js:2037-2196` |
| `pool/record_id.py` | `record:`+sha256 with JS number formatting | `record-identity.js` |
| `runtime_state.py` | read-only quota-cache.json, reset-credits.json, runtime-observability.json, the app-bind and app-helper status files, and inference-activity/ for cached quota and "Last routed" | replaces the `status --json` call |
| `auth/oauth.py`, `auth/claims.py`, `auth/login.py` | PKCE, callback on ::1+127.0.0.1:1455, manual paste, exchange, workspaces + `/wham/accounts/check`, add vs. re-sign-in writes that preserve selection | `auth/*`, `login-oauth.js`, `account-pool-write.js` |
| `usage.py` | `wham/usage` GET with identity check, ≤3 concurrent, 5 s timeout, classified failures | `fetchQuotas`, Claude Swap `oauth._classify_usage_error` |
| `settings.py` (replaced `prefs.py`) | `settings.json` in the data root; migrates the old theme file once | Claude Swap `settings.py` |
| `data_paths.py`, `fsutil.py`, `locking.py` | data root, atomic 0600 writes, file lock | Claude Swap `paths.py`, `fsutil.py`, `locking.py` |
| `usage_store.py`, `poll_policy.py`, `pace.py` | shared usage cache, cadence, weekly pace | Claude Swap `usage_store.py`, `poll_policy.py`, `pace.py` |
| `logging_config.py`, `json_output.py` | rotating log and `--debug`; `schemaVersion` and the error envelope | Claude Swap `logging_config.py`, `json_output.py` |
| `sessions.py` | registry of running `run` sessions | new (Claude Swap tracks its session-mode profiles in `session.py`) |
| `tui/` | Textual app: 8-action menu, pickers, confirm, theme preview, watcher worker | `src/dashboard.tsx` |

## Phase 0: go/no-go gate + compatibility harness (before features)
**Gate (needs a maintainer's approval because it uses a real ChatGPT login).**
Launch real Codex 0.172 the way managed mode does. Override only
`openai_base_url`, pointing it at a logging stub, so account checks still go
to chatgpt.com. Send one prompt; the stub answers it, so no model request
reaches OpenAI.
- **What to record:**
  - whether it tries a WebSocket first and falls back to SSE on 426
  - request paths, headers and compression
  - how it reacts to 429 and 503
- **Run it in a temporary Codex home.** Copy only auth.json, delete it right
  afterwards, and never commit it. That keeps the test thread out of the
  maintainer's history.
- **Outcome:**
  - If the fallback works, Phase 2 stays as sized.
  - If it doesn't, Phase 2 adds an aiohttp WebSocket gateway (+~800 lines).
    Revisit whether to continue before starting Phase 1.

**Compatibility harness.** Upstream becomes a **dev-only test oracle**: Node
and pinned codex-multi-auth 2.26.2 run only in tests, under `compat/` with
their own lockfile. pytest runs these against the real upstream:
1. **Round trips.** A pool written by Python normalizes identically in
   upstream. Upstream fixtures read identically in Python:
   - V1 files
   - duplicate rows
   - workspaces
   - WAL, reset-intent and pending-auth
2. **Lock interop.** Python blocks Node and Node blocks Python.
   - Dead-owner recovery works both ways.
   - Stress test: concurrent Python and Node writers, with no lost write.
3. **Derivations match upstream.** recordId, path probing (env and directory
   permutations), and the OAuth authorize URL.
4. **Snapshot oracle.** Python's snapshot (selected, last routed, cached quota)
   equals upstream `status --json` on the same fixtures.
5. **Safety guard.** A `conftest.py` audit hook refuses writes outside temp
   homes, as Claude Swap does. That hook doesn't cover Node children, so every
   oracle spawn goes through one helper that sets:
   - a temp `CODEX_HOME` and `CODEX_MULTI_AUTH_DIR`
   - `CODEX_MULTI_AUTH_SYNC_CODEX_CLI=0`
   - `npm_config_ignore_scripts=true`
   - `CODEX_MULTI_AUTH_APP_BIND=0` and `..._APP_LAUNCHER_INSTALL=0`
   - cwd set to the temp dir

   This matters because the install-setup gate depends on cwd. Without it, a
   test run could bind Codex.app on a dev Mac.
6. **CI matrix.** ubuntu, macos and windows × Python 3.12 and 3.14, with
   Node 22 for the oracle jobs only.

## Phase 1: Python dashboard + CLI (shippable)
- **Parity with PR #1 for everything except `run`:**
  - all 8 actions, keyboard-operable
  - duplicate-email targeting
  - stale-selection reload
  - empty-pool path to Add account
  - Watch: whole %, countdowns, stale and Not reported markers
  - theme preview with Esc restore
- **Sign-in.** It runs outside Textual. We keep today's exit-and-relaunch,
  because `App.suspend()` has an open hang bug (Textual #6692).
  - Browser and manual paste are both supported. Device auth comes later.
  - Cancel returns to the dashboard with a notice.
- **Not in Phase 1, by design:**
  - token refresh (avoids the refresh-lease risk until Phase 2)
  - writing `~/.codex/auth.json`
  - upstream's recommendation text
- **`run` until Phase 2.** It prints a clear "not yet available" message.
  **Phase 1 is only useful alongside an existing codex-multi-auth router.**
  - A router's sessions follow Python pins (it re-reads the pin and
    generation on each request), and its refreshes keep access tokens fresh
    for Watch.
  - Without a router: no `run`, no refresh. Tokens age out and Watch shows
    "Quota unavailable".
  - So Phase 1 is a private milestone, not a general release.
- **Tests:**
  - port the intent of all 22 TS tests to pytest
  - Textual pilot tests for the dashboard
  - a fake OAuth server and a fake usage server, through injectable base URLs
  - oracle interop tests
  - packaging check: build, install into a temp venv, then `--version` and
    `list --json` on an empty home, plus a wheel/sdist allowlist

### Phase 1 status (2026-11-29)
Built and tested on the `python-port` branch: the pool layer, `runtime_state.py`, `usage.py`,
`auth/`, `prefs.py`, `local.py` (the real backend), `cli.py` and the Textual dashboard (`tui/`).
`codex-swap run` reports that managed launches are not in the Python version yet.

Deliberate differences from codex-multi-auth, all compatible with its router:
- Unknown pool fields from a newer upstream are preserved on Python writes; upstream drops
  them on its own next save.
- `.pending-auth.json` entries are applied on every read but pruned only by upstream's saves.
- Reads never write: a V1 pool is migrated in memory and saved as V3 on the next edit.
- Sign-in uses Codex Swap's own prompt (open the browser, paste the redirect URL, or go back)
  instead of upstream's menu, and prints the link rather than copying it to the clipboard.
- New rows store the `recordId` upstream's router would derive, so references stay stable.

Still to check by hand: a real browser sign-in against auth.openai.com (the token request uses
urllib's default User-Agent), and the dashboard in Windows Terminal.

## Phase 2: Python router for `codex-swap run`
1. **Spike first: capture Codex 0.172.0 against a logging stub.** Check:
   - which paths it calls
   - whether it tries WebSocket first, and whether a 426 makes it fall back to
     SSE
   - auth header and other headers
   - zstd request bodies
   - how it reacts to 429/503
   - whether `/wham/usage` bypasses the proxy

   This gate decides whether a WebSocket gateway is required. Without one,
   `/responses` WebSocket upgrades are answered with 426.
2. **Launcher.**
   - Resolve the Codex binary (override env var, PATH, npm global; Windows:
     `.cmd` → `bin/codex.js`).
   - Allow only run/resume/fork arguments.
   - Pass `--no-daemon`, plus `-c openai_base_url=…`, `model_provider="openai"`
     and `cli_auth_credentials_store="file"`.
   - Scrub the env and set NO_PROXY.
   - Run the proxy in-process: no helper, shim or reaper.
   - Resume:
     - read-only SQLite provider lookup
     - legacy proxy-provider table
     - `resume --all` passed to native Codex
   - Ignore SIGINT while Codex runs, and pass its exit code through.
3. **Proxy** (aiohttp on 127.0.0.1:0):
   - client auth: client key, a live pool token, or the auth.json token hash
   - `/responses` pass-through, with SSE via `iter_any`, no default timeout,
     header filtering, and body decode (gzip, deflate, br, zstd)
   - WebSocket upgrades on `/responses` answered with 426 (verified fallback)
   - "no eligible account" and "pinned account unavailable" answered with a
     429 error body; Codex retries 503 about 30 times
   - simplified `/models`
   - generic pass-through for other paths
4. **Selection, re-read on every request:**
   - pin plus `affinityGeneration` semantics
   - eligibility: enabled, workspace, invalidated, `rateLimitResetTimes`,
     cooldown
   - sticky cursor
5. **Failure policy (PRODUCT.md).**
   - Rotate on a confirmed quota 429, and on transport errors, only before
     headers.
   - On a capacity 429, back off.
   - On a token-invalidation 401, mark the account and surface the error
     (since 2026-12-12 never as a 401: see "Dead logins").
   - Once the response has started (`prepare()` called), never replay.
   - Pinned mode never rotates.
6. **Tokens.**
   - Refresh with upstream's exact cross-process lease (lock and result file
     names, 20 s result lifetime, never steal).
   - Native-login sync: adopt a newer `auth.json` token pair into its matching
     pool row, as upstream does. Otherwise Codex's own refresh and ours spend
     the same single-use refresh token.
   - Per-workspace backend origins: Codex 0.172 discovers a
     `backend_origin` per workspace (data residency). Default to
     chatgpt.com, as upstream does. The capture spike decides whether an
     account with a non-default origin needs routing to it.
   - Write a pending-auth entry when the pool is locked.
   - Write back `rateLimitResetTimes` (same key format), cooldown and cursor in
     transactions.
7. **Tests:**
   - port `test/rotation.test.mjs` (switch between turns plus quota fallback)
     against a fake upstream
   - SSE tests: chunk timing, client disconnect, no replay after headers
   - refresh-lease interop against the Node oracle

### Phase 2 status (2026-11-29)
Built and tested on `python-port`: `launcher.py`, `proxy/` (aiohttp router in a background
thread) and `auth/refresh.py`. `codex-swap run` / `coswap run` launch Codex through it.

Matches upstream (oracle-checked): rate-limit marker keys and the per-model cursor family
(every Responses model maps to `gpt-5.2`; other routes use `codex`), cursor write fields,
retry-after and quota detection, the refresh lease in both directions (one token request,
no lock stealing), pending-auth journals and native-login sync.

Deliberate differences, following PRODUCT.md:
- Rotation only before any response byte, on a confirmed quota 429, a 401 that does not
  invalidate the login, a transport error, or a refresh failure; capacity 429s and 5xx pass
  through for Codex's own retries. Pinned mode never rotates. A pool login's 401 never reaches
  Codex, and one that invalidates the login ends the request (see "Dead logins" below).
- No usable account and an unreadable pool answer 429 (upstream 503; Codex retries 503 about
  30 times).
- `/models` returns the selected account's catalog without merging accounts; voice calls are
  forwarded without upstream's translation, so voice is not supported through the router.
- The router never copies Codex's own login (`~/.codex/auth.json`) into the pool, unlike
  upstream's native-login sync. Codex Swap never writes auth.json either, so Codex's login and
  a pool entry for the same workspace stay independent instead of sharing a single-use refresh
  token. (`refresh.sync_native_login` remains ported and tested, unused by the router.)
- Managed launches use Codex's native mode, so conversations stay under the `openai` provider
  and Codex's own ChatGPT login must be valid. Codex refuses overrides of its built-in provider,
  and API-key mode forces an onboarding that writes auth.json, so there is no login-free native
  launch. Nothing else in Codex Swap uses Codex's own login; the token refresh only reads
  `auth.json` to leave that login for Codex to refresh (see "Dead logins" below).
- The launcher refuses `-c` overrides of the router settings, forwards SIGTERM/SIGHUP to Codex,
  and resolves Codex from CODEX_SWAP_REAL_CODEX_BIN or PATH only.

Still to verify: the launch in a real terminal against a real home, one real model turn
through the router (needs approval), and Windows.

### Phase 3 status (2026-11-29)
Prepared on `python-port`: the TypeScript implementation, its tests, npm packaging and the
Node CI workflow are removed; README, the user guide, architecture, contributing, release
checklist, AGENTS.md and NOTICE.md describe the Python version. The merge to `master` and
the release wait for one real `coswap run` turn, which needs Codex's own login to be valid.

## Phase 3: cutover
- Delete the TS (`src/`, package.json, the Node build). Keep `compat/` as the
  test oracle.
- Rewrite README, USAGE, ARCHITECTURE, CONTRIBUTING, RELEASING and AGENTS.md
  for Python.
- Switch CI to Python.
- Ship a private GitHub release (PyPI is a separate decision).

## Claude Swap parity

Codex Swap was brought to Claude Swap 1.2.0's behaviour phase by phase (P1 to
P8, all merged), using the closest Codex equivalent where Claude Swap relies on
Claude-only internals. Claude Swap installs from PyPI; Codex Swap installs from
GitHub (or a checkout), so every hint that names an install command (the menu
bar's missing extra, the framework-build warning) prints it for the way the
running copy was installed (`upgrade.install_command`, from its
`direct_url.json`).

### P1 status (2026-11-29): foundation

Ported from Claude Swap: the data root (`~/.codex-swap/`, or
`$XDG_DATA_HOME/codex-swap` on Linux), `settings.json` with strict writes,
clamping on load and unknown-key reports, the rotating log and `--debug`, the
`--json` envelope with `schemaVersion` 1 and the error object, the usage store
with its poll policy, and weekly pace. The dashboard ticks every three
seconds; the store decides whether any request goes out. `run` records
running sessions in `sessions/`. The old `preferences.json` theme is copied
into `ui.theme` once.

Deliberate differences:
- The usage cache is a new file, so it starts at `schemaVersion` 1 (Claude
  Swap's is 2), and rows are keyed by account identity rather than slot
  number with an identity check.
- The dashboard's `f` fetches readings older than the 180 s serve TTL even
  before their plan (the store's `respect_plans=False` mode). Claude Swap's
  explicit refresh is no faster than a normal pass, and Codex Swap's earlier
  `f` fetched every account at once.
- `list` and `status` still show codex-multi-auth's cached quota; they start
  reading the usage store in P2.
- A switch does not yet pull the newly selected account's poll plan forward
  (Claude Swap's `_replan_new_active`); that comes with the switcher work in
  P2 and P3.

### P2a status (2026-11-29): the pool-reorder gate

The gate came out yes: Codex Swap can reorder the shared pool while
codex-multi-auth's router and its own `coswap run` router are running on it,
as long as the reorder does not advance `affinityGeneration`.

`tests/test_reorder.py` runs codex-multi-auth 2.26.2's real router in both of
its modes, provider and native. Its account manager from before the write
saves after the write. Without the bump, swap, move, insert and "remove above
the pin" keep the pin, the cursors and the order. With the bump, the pin goes
to another account, or disappears after an insert before a last-row pin.

`model.swap` and `model.move` never bump. `add --slot` is the login write's
append followed by a move.

Deliberate difference from codex-multi-auth:
- Removing an entry above the pinned one no longer advances the generation;
  the pin keeps its account and its index shifts by one. codex-multi-auth's own
  delete (`login-menu-actions.js`) always bumps. Its comment gives session
  affinity as the reason, but its 2.26.2 router clears affinity on any account
  list change by itself, as the gate shows. Removing the pinned entry, an
  entry below it, or any entry without a pin still bumps, as upstream does.
- Codex Swap's router keeps a request's skip reasons by account rather than by
  slot, so a reorder during a request cannot report a reason against another
  account.

Found but not fixable here, because the generation has no part in it: if
codex-multi-auth's router serves another request before an older request
finishes, that older request re-remembers its session against the slot its
account had before the reorder. That session's next request then goes to
whichever account holds that slot now, until the affinity entry expires
(20 minutes) or is cleared. This happens with or without the bump, after
codex-multi-auth's own delete too, and never in pinned mode.

### P2b status (2026-11-29): CLI and account parity

The command line is rewritten to Claude Swap's verb table (`cli.py` for the
parsers, help and guards; `switcher.py` for the operations, messages and JSON
shapes): `list`/`ls`, `status`, `switch` (bare rotates; `--strategy best` or
`next-available`; `<num|email|alias>` with `--force`), `add` with `--slot` and
`--alias`, `remove`/`rm` with its confirmation, `enable`, `disable`,
`threshold`, `priority`, `alias`, `swap`, `move`, `config`, `tui`, `watch`,
`theme`, `purge`, `help`, `--version`, `--debug` and the root guard.
Per-account alias, threshold and priority live in `accounts.json`
(`accounts_meta.py`), keyed by account identity. `list` and `status` read the
usage store (closing P1's two open items: they no longer show only the cached
quota, and a switch pulls the new account's poll plan forward). `auto` and
`run` keep their earlier forms until P3 and P5.

Deliberate differences from Claude Swap:
- A usage error exits 1, not argparse's 2, and in JSON mode it prints the
  error envelope: Codex Swap's exit statuses stay 0, 1 and 130. `--version`
  prints `codex-swap X` for both commands. The hidden legacy flags Claude
  Swap's parser keeps (`--list`, `--switch`, …) come along with its parser.
- The active account is the selected one (the pin, else the router's
  cursor), and a switch pins it through the pool transaction. `status` adds
  the Codex-only mode and last routed account. Switching to the pinned
  account is a no-op; `--force` pins it again and clears its rate-limit
  markers, the Codex counterpart of rewriting the live login (Claude Swap's
  other `--force` effect, skipping the backup, has none). An account must be
  Ready, even with `--force`. Switching to the account automatic mode already
  uses pins it (`reason: "pinned"` in JSON).
- `add` is browser sign-in and also signs in again to a saved entry
  (`add <num|email>`). The sign-in is saved first; `--slot N` then moves it,
  asking before it removes another account at N. Declining, or having no
  terminal and no `--yes`, leaves the sign-in where the login write put it.
  `add` never changes the selection. Slots are dense, so `--slot N` accepts 1
  to the count plus one, and `move a N` always trades places with the account
  at N.
- `remove` keeps `--yes` and refuses without a terminal (Claude Swap always
  reads the answer from standard input). It ignores the session registry
  until P5.
- `list` marks weekly pace with the dashboard rows' `(ahead)` (Claude Swap's
  `list` prints `(ahead of pace)`), shows the plan the usage endpoint named
  (no lapsed-subscription highlight: the endpoint reports none), and prints a
  sign-in hint instead of Claude Swap's first-run "add the current login?"
  prompt. Percentages round halves up, as the dashboard does (Claude Swap's
  `%.0f` rounds them to even); a window whose reset has passed shows `in 0m`,
  as in Claude Swap. Duplicate logins are found by an identical refresh token
  or the same user in the same workspace. The lockstep warning also skips
  accounts at 0% in both windows, since an unused Codex window may report a
  rolling reset.
- `run` and `auto` keep their arguments, but share the new error output: an
  `Error: ` prefix, argparse-style usage lines, and `coswap` in hints.
- `add --slot` with the count plus one, for an account already saved, moves
  it to the last slot (the rows after it shift up).
- JSON keeps the earlier fields and adds Claude Swap's, without
  `organizationUuid`, `isOrganization` and `loginExpiresAt` (script output
  then carried no workspace ids, and Codex exposes no refresh-token expiry;
  P6 adds `accountId` and `workspaceId` for `import-usage`);
  `workspace` stands for `organizationName`, and a disabled entry, which Codex
  Swap never reads, has `usageStatus: "disabled"`.
- Emails match without regard to case. At a terminal, an email shared by two
  workspaces asks which one for `switch` and `remove` only.
- The command line's colors follow `ui.theme`, but `auto` uses the dark
  colors without asking the terminal for its background.
- `purge` removes the data root and the old preferences file (so the theme is
  not migrated back), refuses when the Codex home or the pool lies inside the
  data root (or the reverse), and needs `--yes` without a terminal.
- `add --slot` over another account is one pool write. While the pin survives
  it, the generation is left alone, as for a reorder, so a running
  codex-multi-auth router keeps its pin (docs/ARCHITECTURE.md, "Pool
  reorders").

### P3a status (2026-11-30): the auto-switch engine

Claude Swap's `autoswitch.py` and `lines.py` are ported (`autoswitch.py`,
`lines.py`, with the pool view in `autoswitch_pool.py`). The port covers:
- the events and their JSON forms, `TickOutcome` (the `--once` exit codes
  0/1/2/3) and `ThresholdMap`;
- the per-window lines and per-account thresholds and priorities;
- the proactive, at-limit and failover triggers, the cooldown, the hysteresis,
  the all-above margin and the no-return bar with its recovery and horizon
  rules;
- all four strategies, the consume-first two-phase commit, the
  one-alternate-per-tick cadence with escalation, the idle-hold, jitter and
  sleep rules, and dry-run.

`coswap auto` is Claude Swap's `_auto_command`. The new `autoswitch` and
`restore-auto` pool ops are proven against codex-multi-auth's router. The Auto
screen, the Switch screen's `b` and the dashboard's engine thread are P3b.

Deliberate differences from Claude Swap:
- The active account is the selected one (the pin, else the router's codex
  cursor). A switch moves the pin (`autoswitch` op) instead of swapping a login.
  The op keeps the router's rate-limit markers and writes
  `lastSwitchReason: "best"` for every trigger: codex-multi-auth's values have
  none for at-limit or failover.
- Candidates must be routable for a pin (Ready, and no marker or cooldown the
  router honours), not only enabled. The check covers the codex family and the
  Responses family (`gpt-5.2`), where a usage-limit 429 leaves its marker; a
  codex-family check alone would miss it. Claude Swap's spare poll slot for
  disabled accounts goes to the accounts held out of routing.
- A marker, cooldown or sign-in problem on the pinned active account is an
  at-limit trigger at once, whoever pinned it, judged by the router's own rule
  for a pin: the router still serves a pin through its six-second
  network-error cooldown, so that cooldown is not a trigger. In automatic mode
  the router skips such an account itself, so it is not a trigger either.
- The state file names accounts by identity (`model.key`), not slot number;
  events still carry slot numbers.
- Freshening uses the shared refresh protocol. Only an invalidated refresh
  token quarantines a target (Claude Swap also quarantines a missing refresh
  token and an identity conflict). A held refresh lease is the one systemic
  refusal (`lease-busy`); any other failure skips the target for the tick.
  `skip-live-session` uses the session registry, whose entries name no account
  until P5.
- The idle-hold reads the usage store's `token-expired` sentinel: no router has
  used the account lately, since routers refresh a token when they use it.
- `no-active-account` means an empty pool; there is no unmanaged live login.
- An unexpected error in a tick is reported by its type only, as everywhere in
  Codex Swap.
- Added for Codex: the `automatic-restored` event and the
  `another-engine-live` no-switch reason. A live loop owns its pins (ownership
  record, heartbeat, hand-back on every stop path, crash recovery at every
  command start), and only one live loop runs at a time.
- The loop also stops on SIGHUP. Ctrl-C stops it through a signal handler, so
  the hand-back is not interrupted; it still prints "Auto-switch stopped" and
  exits 130, and a second Ctrl-C interrupts at once.
- `coswap auto` keeps the Codex-only `auto status` (which now reports the loop
  and its pin) and `auto on`. `--debug` is global; a JSON error is the envelope
  on one line; a usage error exits 1.
- Crash recovery runs at every command start, the live loop's own included, so
  a restarted `coswap auto` begins in automatic mode. Taking over a dead
  owner's "before" applies to an engine that finds one later (the dashboard's
  and the menu bar's).

### P3d status (2026-11-30): expired candidates are refreshed

Claude Swap's collection refreshes an expired inactive account's token before
reading its usage, and defers the active account's refresh to the CLI that
owns it. The live engine now does the same (`AutoSwitchEngine._refresh_expired`,
`PoolSource.refresh_expired`). A candidate whose token expired while the
engine's pin kept every router on another account is refreshed through the
shared lease and read in the same pass, so it stays a target. The active
account keeps the idle-hold, and the router refreshes it when it uses it.
The refresh is claim-gated, as in Claude Swap's fetch path. A failure is
recorded as the read's failure, so its backoff keeps a failing account from
taking every tick's poll.

Deliberate differences from Claude Swap:
- Only a live engine tick that may write the pool refreshes (live, and no
  other live loop owns the pins). Claude Swap's every collection refreshes,
  `list`, `status` and the dashboard included. In Codex Swap, quota watching
  stays read-only, and a dry run or a `--once` run under a live loop leaves an
  expired candidate as `token-expired`.
- Only the accounts a tick is about to fetch are refreshed. An expired
  candidate outside that set, or one whose claim or refresh failed, reads as
  `token-expired` for the tick. Claude Swap would serve its stored reading.
- A failed refresh is recorded as `invalid_grant`, `lease-orphaned` or
  `codex-login` (see "Dead logins" below), `lease-busy` (Claude Swap's
  `consume-busy`) or `refresh-failed`. An invalidated login is quarantined by the engine and
  marked in the pool by the shared protocol, not by the usage store's
  dead-token strikes.
- Refreshes run one after another before the pass's requests. Claude Swap's
  run inside its parallel fetches.

Not ported (P3c, decided 2026-11-30): codex-multi-auth's RefreshGuardian, the
background loop that keeps every account's token fresh. A port was built and
tested but not merged, because codex-multi-auth starts the guardian only from
its plugin entry (`index.js`), never from `runtime-rotation-proxy.js`, the
router `proxy/server.py` ports. Running it in Codex Swap's router would make
that router diverge from upstream's CLI router, and it would not help a setup
that routes through codex-multi-auth's own CLI. The live engine's refresh of
expired candidates (above) covers the case that mattered: a pin that keeps
routers off other accounts while their tokens expire.

### P3b status (2026-11-30): the Auto screen and Best pick

Claude Swap's `tui/autoview.py` is ported (`tui/autoview.py`), with its
`ConfirmModal` (`tui/modals.py`) and the threshold tick on the card's bars
(`widgets.bar_cells`, checked cell for cell against Claude Swap's). The view
runs the engine in a thread worker, opens in dry-run, and has the badge,
summary line, "Next best" list and decision log, Claude Swap's keys (`l`, `t`
with ← → and Enter, Escape or `q`) and store-only polling while it is up. The
Switch screen has Claude Swap's `b` Best pick (`switcher.best_pick`, shared
with `switch --strategy best`).

Deliberate differences from Claude Swap:
- One engine per view: `l` switches it with `set_live` instead of starting a
  new engine, because a live engine owns the pins it writes.
- Leaving pops the view at once, as in Claude Swap, but the app keeps the
  stopping engine until its hand-back (`stop(wait=True)`, in a worker) is
  done. The user's next pool write and every exit wait for it; a second Ctrl+C
  closes the dashboard at once while the process still finishes the
  hand-back. SIGHUP and SIGTERM, which Textual leaves at their default
  (end the process at once), get handlers while an engine exists.
- Engine events reach the view with `post_message` instead of
  `call_from_thread`, so the engine thread never waits on the UI thread.
- The session threshold is applied to the engine once, when adjusting ends:
  the ported engine's `apply_threshold` also wakes it, which Claude Swap does
  only at the end. The card's tick and "Next best" follow each step.
- Best pick's no-switch notice shows the command's message (Claude Swap's
  shows the JSON reason code, such as `already-best`).
- "Next best" rows never wrap (P3b drew the `[workspace]` tag on them; P4b
  removed it, as Claude Swap's rows carry none); candidates are the
  routable accounts (`Row.routable`, the engine's own rule), and ties are
  broken by slot number rather than Claude Swap's slot string.
- Codex-only: the PINNED/AUTOMATIC line with the router's reason, and `a`,
  shown while the pool is pinned, for automatic selection.
- Claude Swap's bindings are kept as they are. On Textual 8.2.8 (the version
  Claude Swap 1.2.0 also requires) the footer then hides the ← → step labels
  while adjusting, because the focused log has arrow bindings of its own; the
  keys still work and the summary line says "← → adjust · enter done". This
  was shown with a minimal screen with the same bindings, not by running
  Claude Swap itself.

### P4 status (2026-11-30): TUI parity polish

Claude Swap 1.2.0's TUI details are ported (`tui/app.py`, `tui/widgets.py`,
`tui/modals.py`, `codex_swap.tcss`):

- Themes `dark`, `light` and `auto`, cycled by Ctrl+T in that order and saved
  in `ui.theme` (a saved `system` reads as auto); auto follows the probed
  background as `_resolved_theme` does. The accent stays #2B8FFF.
- The keys of 1.2.0's bindings: `q` quits from anywhere on the dashboard
  (submenus included) through `quit_app`; Escape and ← go back without a
  footer hint; Switch's Enter, `b`, and Escape, `q` or `s` back; Watch's keys;
  the Remove confirmation is `ConfirmModal` ("Remove account", Remove first
  and focused, `y`, `n`/Escape; `q` no longer cancels).
- The mouse is on. Clicks and footer keys reach the same actions as their
  keys, and are dropped while a quit waits for an engine's hand-back.
- Switch leaves at once with a "Switched to …" toast; "Another action is still
  running"; "snapshot Xm ago" and "refreshing Ns" on Watch; a 1.5 s row flash;
  `OutputModal` for a failed action ("<action> — failed").
- Card and row badges in `_append_plan`'s order (alias, `th N%`, the plan with
  its age after 12 hours); "(ahead of pace)" on cards and "(ahead)" in rows.
- `ui.orgTag` in the views Claude Swap tags (`tag_shown`), with
  `model.workspace_tag` shared with `list` and `status`.
- Watch's title is Claude Swap's "watching all accounts" with its status text;
  the earlier account count, "updated …" and "checking usage…" are gone.
- When codex-multi-auth's cached quota is the newer reading (it names no
  plan), `LocalBackend.usage` keeps the stored reading's plan and that
  reading's time (`Quota.plan_at`, display only, never serialized), so the
  badge matches `coswap list`.

P4b (2026-11-30) ported the last differences review found
(`tui/dashboard.py`, `tui/app.py`, `tui/widgets.py`, `tui/autoview.py`):

- The menu and the account lists are plain `ListView`s: the cursor stops at
  the first and last rows (`dashboard.py` 207-211, 291-295).
- Choosing a disable / enable row starts the change and goes back to the main
  menu at once (`dashboard.py` 191-194); a failure still opens the output
  modal.
- After the confirmation a removal starts and the remove submenu stays open
  (`dashboard.py` 174-181, `app.py` 320-336).
- The disable / enable rows and "Next best" carry no workspace tag
  (`dashboard.py` 107-119, `autoview.py`); the remove rows keep `ui.orgTag`'s.
- The switch toast, for a switch and Best pick alike, is "Switched to
  <email>", titled "Switch" (`app.py` 276-280).
- A card without usage says why: "usage unavailable · <note>", the note being
  `switcher.ERROR_NOTES.get(kind, kind)` as `coswap list` prints it
  (`widgets.py` 304-313). `LocalBackend.usage` carries the usage store's
  `lastError` as `Quota.last_error` (display only, never serialized; no
  `--json` change), unless a sentinel says why instead, as in `list`.
- Nothing marks a running edit: the " · saving…" note on the menu, Switch and
  Watch titles and the Auto-switch view's mode row is gone; the busy toast
  covers a second action.

Deliberate differences from Claude Swap:
- Rows never wrap and never cut a usage figure: the fit drops the Codex-only
  "↳ last routed" note (and on a card the reading's age) first, then shortens
  the name with `…`. Claude Swap's fit drops only its re-login note and lets a
  row run out at the right edge. Menu entries are cut the same way, keeping an
  entry's action (`→ disable`) whole.
- A workspace label that ends in its id is tagged `[Token account · id:9d9b5f]`
  rather than nesting brackets; Claude Swap's org names carry no id.
- The Codex-only "Sign in again" rows carry the workspace tag under
  `ui.orgTag`, like the remove rows. "Next best" rows shorten a long name so
  the figure stays whole (Claude Swap's fit drops only its re-login note).
- After a removal the remove submenu's entries follow the pool: the removed
  account leaves the list once the snapshot is re-read, and the highlight
  stays at its place. Claude Swap's list keeps the stale entry until it is
  reopened.
- Sign-in ("Add new account", "Sign in again") is refused while another action
  runs, like Claude Swap's add actions, because it leaves the app.
- "snapshot Xm ago" is measured from the last successful read of the pool
  (each tick reads it); Claude Swap stamps its snapshot at the end of a pass.
- The row flash compares the reading a card shows, so a newer
  codex-multi-auth cached quota flashes the row too.
- The Remove confirmation always names the workspace
  (`Remove account 2 (you@example.com [Business])?`), and its body is Codex's:
  the saved login is deleted, the chats stay in Codex.
- The output modal shows the backend's message written for users, or a
  generic one; Claude Swap's shows the action's captured, colored output.
  A failed theme save keeps Codex's message without the exception text.
- The first readings after the dashboard opens do not flash (Claude Swap's
  first snapshot already carries its readings).
- The plan badge is never amber: Codex reports no lapsed subscription.
- Codex-only parts kept: the PINNED/AUTOMATIC row, the accounts panel's fit
  to the terminal height with its "… N more · w watches every account" line,
  and browser sign-in for Add.
- The card's failure note shows only a failure kind Codex Swap writes
  (`usage_store.failure_kind`: `classify_error`'s kinds with `http-<code>`,
  `classify_auth`'s refusals of a login, and the auto-switch engine's refresh
  failures). Anything else in
  `cache/usage.json`, including `classify_error`'s last resort (an
  exception's class name, which Claude Swap's card shows), is left out, so
  no message, URL or token from the file reaches the screen. `coswap list`
  and `--json` still print the stored value as before.

### P5 status (2026-11-30): run parity

Claude Swap 1.2.0's session mode, directory mappings and run-session guard are
ported (`cli.py` `_run_command` 112-202, `_run_launch` 205-270, `_map_command`
296-366, `_unmap_command` 369-402; `session.py` `SessionManager.run` 752-870
and `exec_default` 992-1006; `mappings.py`; `switcher.py` `resolve_account` 1075-1100,
`slot_for_directory` 1819-1837, `list_mappings` 1839-1864, `_prune_mappings`
1023-1035, `_ensure_no_live_session` 3290-3316 and `_refuse_session_shell`
7633-7662 with its nine call sites):

- `coswap run [NUM|EMAIL|ALIAS] [--debug] [-- codex args]`: Claude Swap's
  grammar, everything after `--` going to Codex. The account is the router's
  forced pin (codex-multi-auth's `forcedAccountIndex`, issue #623) by identity,
  passed to `start_proxy(session_account=...)`; it wins over the stored pin,
  never writes the selection and fails closed with `pin_source: "forced"`.
  The forced pin is proven against the oracle (`tests/test_session_pin.py`).
- With no account, the nearest mapped ancestor of the current directory, else
  the default account (the shared pool) with Claude Swap's notices. The
  `Launching Account-N (email) [session mode]` banner and every notice go to
  stderr.
- `map [NUM|EMAIL] [PATH]` and `unmap [PATH]`, with `mappings.json`
  (`schemaVersion` 1, keyed by account identity) in the data root; `remove`
  and the `add --slot` overwrite prune the removed account's mappings.
- The registry entry names the session account, which turns on the engine's
  `skip-live-session` and `remove`'s refusal ("has a live session-mode Codex
  instance (PID …). Exit it first, then retry remove."), in the backend so
  the dashboard gets it too.
- `CODEX_SWAP_SESSION=<launcher pid>` and `sessions.refuse_session_shell` at
  Claude Swap's call sites (the table is in ARCHITECTURE, "The run-session
  guard").
- `list`'s "Running instances" lines name each session's account.

Deliberate differences from Claude Swap:
- A session account is a router pin, not an isolated profile: Codex sessions
  share one `CODEX_HOME`, so there is no profile to bootstrap, share or keep
  in sync.
- A disabled account is refused at launch (Claude Swap launches it): the router
  would refuse every request.
- An unavailable session account answers 429 (upstream's forced pin answers
  503; Codex retries a 503 about 30 times). An account that has left the pool
  has no index, so the body says "The pinned account" with upstream's
  "missing" reason and a null `pinnedAccountIndex`.
- `swap` and `move` do not refuse an account a session holds (Claude Swap's
  move the session profile's files and so refuse): the session follows its
  account by identity.
- The guard is checked at Claude Swap's call sites, and also refuses a live
  `coswap auto` at start (Claude Swap's loop fails at each switch instead), the
  Codex-only `auto on` and the dashboard's `a`, and the Auto-switch view's
  go-live. It is best effort: Codex's `shell_environment_policy` can drop the
  variable.
- `list` names the session's account ("Running instances" in Claude Swap lists
  Claude Code's own sessions by entrypoint and folder, with no account);
  `list --json` is unchanged, as Claude Swap's carries no sessions.
- `mappings.json` is written under a lock and a corrupt or other-version file
  is never replaced, as `accounts.json`; Claude Swap's store overwrites it.
- `run`'s help drops Claude Swap's "[EXPERIMENTAL]" label, since `run` without
  an account is Codex Swap's established launch path; an extra argument before
  `--` adds "(Codex's arguments go after --)" to argparse's error.
- The engine checks sessions only in a live tick (when it freshens its target),
  as Claude Swap's does; a dry run decides without looking at them.

### P6 status (2026-11-30): transfer

Claude Swap 1.2.0's `export`, `import` and `import-usage` are ported
(`transfer.py`: `_parse_payload` 49-57, `_validate_imported_account` 60-97,
`_atomic_write_file` 100-122, the slim helpers 125-154, `export_accounts`
157-306, `import_accounts` 309-665 and `import_usage` 668-772; `cli.py`: the
verb table 72-74, the help lines 1533-1535 and 1551, `--account`, `--force`,
`--full` and `--hold` 1622-1652, the hidden flags 1761-1775, the empty-value
and modifier guards 1838-1894 and the dispatch 2009-2020; `usage_store.py`:
`held_until` 316-326, `adopt` 1218-1286, `clear_dead_token` 1304-1326 and the
hold in `_row_eligible` 1344-1346 and `due_candidate`; `json_output.py`
`usage_from_json` 163-265; `fsutil.py`'s `follow_symlinks` 157-249;
`switcher._slot_token_dead` 5906-5961 and `oauth.credential_fingerprint` 85-101
for the auto-heal; the README's "Backup and migration" and "Share usage
readings between machines"):

- `export <path|-> [--account NUM|EMAIL] [--full]`: Claude Swap's envelope
  (`version` 1, `exportedAt`, `exportedFrom`, `swapVersion`, `encrypted: false`,
  `activeAccountNumber` only when that account is exported, `accounts`), each
  account with `number`, `email`, `row` and `alias` when it has one. The row
  replaces Claude Swap's `credentials` and `config`: by default the login
  fields (`transfer.LOGIN_FIELDS`), with `--full` the whole stored row, always
  with the resolved record id. Written atomically 0600 without following a
  symlink, `Exported N account(s) to <path>` on stderr; `-` writes only the
  JSON to stdout. A stderr warning says the file holds logins and how to
  encrypt it (from Claude Swap's README), and that an export moves accounts
  rather than shares them.
- `import <path|-> [--force]`: Claude Swap's input checks and messages, every
  row validated (schema types and `schema.normalize`) before one pool
  transaction through the login write (`auth.login.write_login`, factored out
  of `apply_login` unchanged), matched by `schema.find_matching_index`. Its
  skip, overwrite and auto-heal outcomes, the strike notes (with the
  refresh-token hash the quarantine already uses as the fingerprint), the
  alias-conflict warning, the summary and the run-session warning are Claude
  Swap's. The run-session guard does not apply, as in Claude Swap.
- `import-usage <path|-> [--hold SECONDS]`: Claude Swap's validation, its
  "newer reading wins" rule, its messages and summary, and the hold, which
  every collector honours; while it lasts an expired saved token is no
  sentinel, as in Claude Swap's collector (`switcher.py` 5851-5869). Rows are matched on server-side ids, for which
  `list --json` gains `accountId` and `workspaceId` (additive; `schemaVersion`
  stays 1).
- The flag guards: `--account` and `--full` only with `export`, `--force` only
  with `import` or `switch <num|email>`, `--hold` only with `import-usage` and
  non-negative, an empty PATH refused; `--json` is refused with all three, as
  in Claude Swap. The root guard and dead-owner recovery apply as for every
  command.
- The oracle (`tests/test_transfer_oracle.py`) loads the pool after new rows, a
  `--force` overwrite and an auto-heal, with every row's identity and the
  selection fields as before, and upstream's router serves the pin with the
  imported login. An import while upstream's router is already running (the
  reorder gate's held request and stale save) keeps the appended row, the
  imported login and the selection, pinned or automatic. A seeded fresh home
  loads in upstream with the same cursors.

Deliberate differences from Claude Swap:
- Import writes only the login fields, whatever the file's mode: the routing
  state a `--full` file carries (rate-limit markers, cooldowns, the dead-token
  mark, `lastSwitchReason`, `lastUsed`) is not restored, so a `--full` file and
  a default one import alike. That state is this machine's to learn, and
  restoring `lastSwitchReason` would change the selection record. `--full` is
  a complete record of the row for a backup. (Claude Swap's `--full` import
  restores the whole credential object and `~/.claude.json`.)
- A new account is appended after the last slot, in the file's order. A Codex
  pool has no gaps, so an exported slot number is free only past the end;
  Claude Swap uses a free exported number and never displaces an occupant, so
  appending is its faithful port and no reorder is involved.
- Claude Swap seeds `activeAccountNumber` in a home with no active account;
  here a home with no saved accounts gets the cursors (`activeIndex` and every
  family) at the row the file's active entry was written to, never the pin
  (the file carries no mode, and a pin has no 429 fallback). An existing
  selection never changes. codex-multi-auth's router picks automatically by
  its hybrid score, not the cursor, so only Codex Swap's router and the
  "selected" account in `list` and `status` follow the seed.
- Claude Swap's `switch-to N --force` note, for an import that rewrote the live
  login's stored copy, becomes a note that the selected account uses the
  imported login from its next request: Codex has no live copy to activate,
  since the routers read the pool on every request. It is printed only when
  an existing account's login was replaced, since a new account has no copy
  in use anywhere.
- Claude Swap's run-session warning says a live session keeps the
  pre-import credentials until it restarts. A `coswap run` session's router
  re-reads the pool, so the warning says it uses the imported login from its
  next request.
- `--force` (and the auto-heal) overwrite through the login write: the
  file's login and alias replace the local ones, including its Codex CLI
  mirror (a local mirror the file lacks is cleared, as a sign-in that finds
  the workspace authorized clears it), and the account is enabled, as an
  untargeted sign-in leaves it and as Claude Swap's rebuilt record (which
  drops `disabled`) leaves it; the file's `enabled: false` applies to a new
  account only, so an overwrite can never leave the pin on a disabled
  account. This machine's routing state for the account (rate-limit markers,
  cooldowns, `lastSwitchReason`), its threshold and priority and the local
  enabled flags of its workspaces stay. Claude Swap rebuilds the whole
  record, which also drops a local threshold and priority that the file does
  not carry.
- An entry that would add a second row with an identity already saved here
  (the matcher found no match, for example a backup from before an email
  change, but the record id and workspace are taken) fails the import, since
  no edit could tell the two rows apart.
- Claude Swap's `clear_dead_token` lifts a written account's strike and its
  usage-store backoff. Here the import clears the account's usage-store
  failure state, releases its quarantine entry, and drops an `auth-failure`
  cooldown on its row (the routers do the same when they adopt a rotated
  credential); the login write already clears the "needs sign-in" mark.
- "Dead" is the "needs sign-in" mark or the auto-switch quarantine of the
  row's current refresh token, decided inside the pool transaction. Claude
  Swap's strike lives in its usage store; the messages name the verdict
  (`needed sign-in` or `was quarantined`) and say "verdict" for "strike".
- An entry needs an email, as Claude Swap's does, but any address the login
  write keeps (`sanitize_email`: trimmed, containing `@`) passes, not only
  Claude Swap's narrower pattern, which refuses, for example, an apostrophe.
  A saved login without one is skipped (or refused with `--account`) with its
  own message, since Codex has no "missing credentials" slot.
- An invalid email, slot number or version from an account file is
  described (`a string`) rather than quoted, since a shifted field could hold
  a token, and an invalid email names the entry's position; Claude Swap
  quotes them. An invalid alias is still quoted, as in Claude Swap.
- A row that codex-multi-auth's dedupe would merge with another on its next
  read fails the import (nothing is saved), since it would otherwise vanish.
- `import-usage` matches the email, `accountId` and `workspaceId` (Claude
  Swap: email and `organizationUuid`), and skips a row that matches several
  accounts. A window with a null `pct` carries no reading; Claude Swap's
  spend, per-model and probe-rejection fields do not exist here. Window
  lengths come from the `fiveHour` and `sevenDay` keys, and the plan from the
  row's `plan` (else the stored one), since a Codex reading stores both.
- Export and import messages are plain stderr lines; the warnings are yellow
  in a terminal.

### P7 status (2026-11-30): upgrade

Claude Swap 1.2.0's `upgrade` and its alias `update` are ported (`upgrade.py`,
from `update_check.py`: `_detect_install_method` 74-94, `_read_receipt`
105-112, `_installed_version_on_disk` 311-337, `install_identity`,
`describe_identity` and `_installed_identity_on_disk` 340-393, the menu bar
step 396-423 as a hook, and `run_self_upgrade` 426-507; `cli.py`: the verb
table 76-77, the help line 1540 and the alias line 1543, the hidden
`--upgrade` flag 1792, the no-command guard 1819, and the dispatch before the
switcher 1918-1926 with its "Upgrade cancelled" and exit 130):

- The install method comes from `sys.prefix` as in Claude Swap: a uv tool
  directory, a pipx venv, or a `UV_TOOL_DIR` or `PIPX_HOME` override only
  when the prefix is under it. An unknown method prints Claude Swap's block
  with the commands to run from a checkout instead of PyPI's, and exits 1.
- A uv install runs `uv tool upgrade --reinstall codex-swap-tui`, whatever its
  receipt's source (a directory, an editable checkout, git, an archive or an
  index). The receipt (`<sys.prefix>/uv-receipt.toml`, `[tool].requirements`)
  is read only to refuse, before anything runs, an install whose checkout no
  longer exists. A pipx install runs `pipx upgrade codex-swap-tui`, which for
  a path install runs `pip install --upgrade <path>`, and pip always rebuilds a
  local directory (checked with pipx 1.8.0 on macOS); the checkout check uses
  the install's `direct_url.json`. Nothing here pulls, fetches or contacts a
  remote: the user updates the checkout, and only uv or pipx goes online, for
  dependencies.
- Claude Swap's Windows branch (print the command, exit 1), its "not on
  PATH" error, and its rules: the package manager's failing status is the
  exit status, and the check afterwards is best effort and never changes it.
- `--json` and every account or modifier flag are refused by the existing
  guards, as in Claude Swap. The upgrade runs after the guards and before the
  root guard, as Claude Swap's runs before its root check; it never reaches the
  run-session guard, which Claude Swap does not apply to it either.
- No update check: there is no release lookup (no `gh`, GitHub API or PyPI
  request), no cache and no "newer version" notice. `updates.check` stays a
  valid setting with no effect, and `cache/update_check.json` stays reserved
  and unused.

Deliberate differences from Claude Swap:
- `--reinstall` (Claude Swap: `uv tool upgrade claude-swap`). It rebuilds a
  checkout install whatever uv's cache holds, and keeps the receipt's extra
  requirements and options (checked with a `--with` requirement and an
  `index-strategy` option). uv 0.9.27 rebuilt a directory install without it
  too, but reinstalling makes the rebuild explicit for other uv versions; it
  reinstalls the dependencies from uv's cache (under a second here).
- The report compares a build identity instead of the version string: the
  version, the commit of a git install, and for a directory install a digest
  of the installed files' RECORD rows (with METADATA and the entry points,
  without the scripts or the installer's records, since `uv_cache.json` holds
  source mtimes). A rebuild from a checkout keeps its version, so it prints
  `codex-swap rebuilt from <checkout> (A)` or `codex-swap is unchanged: A
  (built from <checkout>; update that checkout first).`, besides Claude Swap's
  `codex-swap upgraded: A -> B` and `codex-swap is still at A.`; an editable
  install says it runs from its checkout. Claude Swap reports the version
  only and uses its identity (version and commit) for the menu bar.
- Both sides of the comparison are read from disk in a fresh interpreter
  (`-I`) by one stdlib-only script that the running process passes in. Claude
  Swap takes its "before" version from the running process (`__version__`)
  and its "after" version from a stdlib snippet in a fresh interpreter; its
  identity for the menu bar is read in process before and, after, by
  importing the new install's `update_check`, so a changed module could
  compare unlike things.
- A checkout that no longer exists is refused before anything runs, with the
  command to install again from its new location; Claude Swap has no
  checkout installs.
- The manual commands are `uv tool install --force --reinstall .`,
  `pipx install --force .` and `python -m pip install --upgrade .` from a
  checkout (Claude Swap names its PyPI package). `--reinstall` matters: a
  plain `uv tool install --force .` reused uv's cached build of an edited
  checkout in testing.
- Dead-owner recovery (`recover_engine_pin`) still runs first, as for every
  command: it is Codex Swap's own safety rule with no Claude Swap
  counterpart, and it writes only when a loop died with its pin in place.
- Claude Swap restarts a running menu bar service onto a changed build on
  macOS. Codex Swap had no menu bar yet: `upgrade._restart_menubar_if_rebuilt`
  was the empty hook P8 fills in (P8a filled it), called on macOS with both
  identities.

### P8a status (2026-11-30): the menu bar's service layer

Claude Swap 1.2.0's macOS menu bar is split in two phases on one branch,
merged together. P8a ports everything but the menu; P8b ports `menubar.py`'s
app (the menu model, the rumps layer, the engine thread, notifications, Add,
Remove, Disable, history and the settings items) and replaces `menubar.run`.

Ported (with Codex's names: the label `com.codexswap.menubar`, the bundle id
`com.codex-swap.menubar`, the bundle `codex-swap Menubar.app`, the opt-out
`CODEX_SWAP_NO_BUNDLE`, the console script `coswap`, the package
`codex_swap`):

- `launch_agent.py`, all of Claude Swap's (862 lines): the plist and its
  `KeepAlive`, `ProcessType` and log paths, the PATH and the forwarded
  environment (empty values included), the worker stamp and its staleness
  rule, `ps -o etime` parsing, `launchctl` bootstrap, bootout (with the wait
  until launchd drops the job), kickstart, print and print-disabled, the Login
  Items check (`sfltool dumpbtm`), `status`, `ensure`, `install` (with the
  profile-change report), `uninstall` and `set_start_at_login`. The profile
  variables are `CODEX_HOME`, `CODEX_MULTI_AUTH_DIR` and `XDG_DATA_HOME` in
  place of `CLAUDE_CONFIG_DIR`, `CLAUDE_SECURESTORAGE_CONFIG_DIR` and
  `XDG_DATA_HOME`.
- `app_bundle.py`, all of it (330 lines): the wrapper app, its lib links and
  interpreter copy, the `/Applications` fallback, `remove`, `in_bundle`,
  `reexec_reason`, `maybe_reexec` and `interpreter_error`.
- `menubar.py`: `ensure_notification_identity` (50-93), `MenuBarSettings`
  (96-145), `framework_build_warning` (664-720), and the start of `run()`
  (721-775: the bundle hop, the notification identity, the worker stamp and
  the warning) as `prepare_process`. `run()` refuses until P8b.
- `cli.py`: the `menubar` verb (80), its two help lines (1538-1539), the flags
  (1654-1708) and their guards (1897-1915), `_menubar_settings_path`,
  `_set_menubar_auto_switch`, `_print_menubar_auto_switch`,
  `_menubar_extra_missing`, `_menubar_foreground`, `_menubar_start` and
  `_menubar_service` (1172-1430), the dispatch (2029-2044: the macOS-only
  refusal, the service flags, launchd's worker recognised by pid), and
  `purge`'s removal of the menu bar (1997-2008). `--json` stays refused for
  `menubar` by the existing guard, as in Claude Swap.
- `update_check._restart_menubar_if_rebuilt` (396-423) fills `upgrade.py`'s
  hook.
- The `menubar` extra: `rumps>=0.4.0`, marked `sys_platform == 'darwin'`
  (Claude Swap's has no marker), locked from PyPI.

Until P8b, `menubar.APP_READY` was false: `menubar.run()` raised "The menu bar
app is not built yet (phase P8b)", and plain `coswap menubar` (with or without
`--auto-switch`) and `--install-service` refused with it before launchd was
asked anything and before the toggle was saved (`cli._menubar_app_missing`), so
no build of the branch could hand launchd a worker that fails at every login.
P8b removed the flag, the message and the refusal.

Verified against Claude Swap itself: `tests/data/claude_swap_1.2.0_menubar.json`
holds what Claude Swap's own pure functions returned (`build_plist`,
`_plist_dict`, `_path_env`, `program_arguments`, the path helpers,
`_parse_etime`, `_btm_record_disallowed`, `MenuBarSettings.load` and `save`,
`framework_build_warning` and `ensure_notification_identity`), produced by
`tests/data/make_claude_swap_menubar_goldens.py` with Claude Swap's installed
interpreter (`-I`), a synthetic HOME and every path given. The tests compare
Codex Swap's output with it after mapping the names. The `sfltool dumpbtm`
inputs are synthetic (modelled on the format Claude Swap's parser documents),
not a capture of the real tool.

Checked by hand on macOS 27.3 with every runner and directory injected (no
launchd, no `/Applications`): a wrapper app built from uv's CPython 3.13.11 (the
interpreter the installed tool uses) into a scratch applications folder imports
`codex_swap` from the bundle, and the worker stamp it writes carries the same
build identity as the console script's interpreter reads, so a running worker
is not mistaken for a stale one. On Homebrew's framework CPython 3.14 the hop is
skipped ("framework build of Python") and the warning is printed, as in Claude
Swap. The remedies were not run.

Deliberate differences from Claude Swap:
- The build identity is P7's (`upgrade.install_identity`): staleness and the
  upgrade restart compare the version, the commit and the installed files'
  digest, so a rebuild from a checkout, which keeps its version, counts. An
  identity that cannot be read (Codex Swap reads it in a fresh interpreter,
  Claude Swap in process) is never stale and restarts nothing, so a worker that
  cannot read its build is not restarted by every `coswap menubar`. Status
  shows a build as `0.2.0 (build abc1234)` when there is no commit, so two
  checkout builds of one version read differently.
- `resolve_program` also accepts `codex-swap` as the running script, and then
  pins the `coswap` beside it, so the plist (and the running service) does not
  change with the name the user typed. Claude Swap accepts `cswap` only.
- `purge` removes the menu bar only for a purge that goes ahead. Claude
  Swap's CLI also runs its uninstall after the user answers "n" to the purge
  prompt. (P8b moved the removal before the delete; see P8b.)
- `MenuBarSettings` has no `title_scoped` (see Not applicable). As in Claude
  Swap, `load` drops a mistyped value and clamps nothing.
- The remedies name the checkout: `uv tool install --force --reinstall
  '.[menubar]'`, `pipx install --force '.[menubar]'` or `pip install
  '.[menubar]'` for the missing extra, and `uv tool install --managed-python
  --force --reinstall '.[menubar]'` for a framework build.
- Every `launchctl`, `sfltool` and `ps` call goes through one replaceable
  runner (`launch_agent.RUNNER`), the wrapper's `execv` and every location are
  parameters, and the session plist and the stamp are written through
  `fsutil` (0600 files in a 0700 data root). The notification identity's log
  line names the error type only, as Codex Swap's log does elsewhere.

Not ported: `spawn.py`. Claude Swap runs `security` (Keychain) and `claude
auth status` through it, to avoid a `fork` hook's stray stderr line once macOS
has armed MallocStackLogging; its `launch_agent.py` and `app_bundle.py` call
`subprocess.run` directly for `launchctl`, `sfltool` and `ps`, as Codex Swap's
do.

Codex Swap's own: the test audit hook refuses `launchctl`, `sfltool`,
`osascript`, `open`, `defaults` and `killall`, any exec, and writes to the real
`~/Library/LaunchAgents`, `/Applications`, `~/Applications`, the menu bar's logs
and an `Info.plist` beside the test interpreter, and records every refusal so a
swallowed one still fails the test; every test runs with a fake launchd that
refuses any change. `scripts/verify_python_package.py` checks that the wheel
declares the extra. A real LaunchAgent and wrapper app are the user's manual
check (docs/RELEASING.md).

### P8b status (2026-11-30): the menu bar app

P8b ports the rest of Claude Swap 1.2.0's `menubar.py` and its
`snapshot_source.py`, and removes P8a's refusal: plain `coswap menubar`,
`--install-service` and `--foreground` work as in Claude Swap.

Ported:

- The pure helpers (`menubar.py` 146-720): `tightest_pct`, `_window_pct`,
  `_resets_at_ts`, `_live_countdown`, `_rolled_weekly_window`,
  `EngineStoppedEvent`, `engine_exit_applies`, `_age_text`,
  `active_usage_age`, `health_label` with its staleness numbers, `menu_note`,
  `_set_tooltip`, `usage_summary` with the weekly pace marker,
  `format_account_label`, `_local_part`, `format_title`, `format_usage_log`,
  `_usage_log_key`, `should_surface_engine_error`, `parse_switch_history`,
  `_account_display_usage`, `_adapt_snapshot` (`adapt_snapshot`, building
  `MenuSnapshot`) and `_take_worker_snapshot`. They work on Codex's `Quota`
  (the five-hour and weekly windows); the tests compare them with what Claude
  Swap's own functions return for the same inputs
  (`tests/data/claude_swap_1.2.0_menubar_app.json`, made by
  `tests/data/make_claude_swap_menubar_app_goldens.py` with Claude Swap's
  interpreter, `-I`, a synthetic HOME and `TZ=UTC`).
- `snapshot_source.SnapshotSource`: one `LocalBackend.snapshot` and one
  `LocalBackend.account_usage` pass per take, so the usage store paces the
  network; `store_only` while the hosted engine runs; `full` accepted and no
  faster.
- `run()` (721-1409) as `MenuBar`, the app without rumps (Claude Swap's
  `MenuBarApp`: the refresh worker and its in-flight guard, the sync tick, the
  status row kept current in place, active-change detection, the engine
  thread, event draining, every menu item and Settings item, Quit), plus the
  thin rumps binding (`_build_app`: the timers, the callbacks, the tooltip,
  the leak purge of rumps' callback registry, notifications and alerts), with
  every rumps call Claude Swap makes. The menu's order, labels and the
  Settings choices are Claude Swap's.
- Notifications as Claude Swap's: "Account switched", "Auto-switched
  account", "Account quarantined", "All accounts exhausted", "Configuration
  warning", "Auto-switch error" (once an hour per message), "Auto-switch
  failed to start" and "Auto-switch stopped".

The Codex equivalents:

- The active account is the selected one (the pin, else the router's
  cursor). Clicking an account is `switcher.switch_to`; Rotate, Switch to best
  and Next available are `switcher.switch` with no strategy, `best` and
  `next-available`, all with `as_json` so nothing prints or prompts. Remove
  is `switcher.remove_account(assume_yes=True)` after Claude Swap's alert, and
  Disable/enable is `switcher.set_disabled`. The command's guards apply as
  they are.
- Add account opens Terminal on `coswap add` (browser sign-in) through
  `osascript`, with the worker's profile variables set again or unset, every
  word quoted for the shell and the command quoted as an AppleScript string.
  Open full log is Claude Swap's `open -R`. Both go through `menubar.RUNNER`.
- Active-change detection watches the pool file's mtime in place of
  `~/.claude.json`'s.
- The Switch history reads the lines `logging_config.log_switch` now writes
  where Claude Swap's `_perform_switch` logs one: `LocalBackend.change("switch")`
  (every manual switch, from any surface) and `PoolSource.switch_to` (every
  engine switch), `Switched from account X to Y` by slot, or `Activated account
  N (no prior live account)` when nothing was selected. Codex Swap logged no
  switch before.
- The threshold items write `autoswitch.threshold` through
  `settings.set_setting`; Start at login is `launch_agent.set_start_at_login`.
- The engine is `coswap auto`'s `AutoSwitchEngine`, live, with the saved
  settings. Its ownership record (engine id, the menu bar's pid, heartbeat,
  then the pinned account and the mode before it) is the loop's.

Deliberate differences from Claude Swap:

- The engine owns pins (Codex), so its hosting adds what Claude Swap's does not
  need: it claims before its thread starts, so `EngineBusy` (a `coswap auto`
  loop or the dashboard's live Auto-switch view) or the run-session guard is a
  failed start with Claude Swap's notification and the reason on the status
  row; a restart (a new threshold) and turning the toggle back on start the new
  engine only after the old one has handed its pin back (Claude Swap stops and
  starts at once), waiting on a helper thread, and the status row reads
  "running" meanwhile; every pool write the menu makes waits (bounded) for a
  pending hand-back; Quit waits up to 30 seconds for it.
- SIGTERM, SIGHUP and SIGINT are handled (Claude Swap's menu bar keeps the
  default action, death): a watcher thread woken through
  `signal.set_wakeup_fd` stops the engine, waits up to 15 seconds for its
  hand-back and ends the process with status 128 + signal, which launchd's
  `KeepAlive` treats as dying by the signal. SIGINT is taken back from Cocoa
  on rumps' `before_start` (rumps' `App.run` gives it to Cocoa through PyObjC's
  `installMachInterrupt()`), and any end of the app through Cocoa runs the
  same stop and wait on rumps' `before_quit`.
- `purge` boots the menu bar out once the purge is confirmed and before the
  data root goes (Claude Swap removes it after), waits for the worker's
  hand-back and recovers a worker that died first, so the ownership record the
  hand-back needs still exists.
- A click re-checks that its slot still holds the account the menu showed
  (slots are positions here) and otherwise asks to open the menu again;
  Claude Swap acts on the slot number.
- "Account switched" follows a switch (or a pin of the selected account)
  only; a command that switched nothing says why under "No switch". Claude
  Swap says "Account switched" after any call that did not fail.
- Percentages round half up (`format.whole_percent`), as `coswap list` and the
  dashboard do; Claude Swap's `:.0f` shows 12.5% as 12%.
- A passed weekly reset rolls forward by the window length the workspace
  reported, else a week (Claude Swap: a week).
- The log names slots, never emails: `usage account #2: 5h 40% (resets
  21:50) · 7d 13% (resets Dec 1 09:30)` in place of `usage <email>: …`, with
  the reset clock computed from the reading. An engine that crashed is
  "unexpected RuntimeError" (the type only, in the notification, the status
  row and the log); Claude Swap shows the exception's message.
- The switch and disable commands' terminal output (which names emails) is
  discarded, not printed to the service log, and an unexpected error in an
  action shows the CLI's generic message instead of reaching rumps.
- Active-change detection also refreshes when the set of accounts changes, so
  an account added from Terminal appears within a second (Claude Swap's Add
  runs in its own process and refreshes itself).
- A new refresh interval restarts only the display timer, as in Claude Swap;
  the engine keeps `autoswitch.intervalSeconds` and is not restarted (the P8b
  brief listed an interval change as a restart, which the reference does not
  do).
- launchd's unload wait is 20 seconds (`launch_agent._UNLOAD_TIMEOUT_SECONDS`;
  Claude Swap: 5). A menu bar with auto-switch on hands its pin back on the
  bootout's SIGTERM before it exits (up to 15 seconds), and an
  `--install-service` or a repair that bootstraps before then would fail with
  "the previous instance was still shutting down". The wait ends as soon as
  the job is gone.

- `purge` refuses, before its prompt, while a live auto-switch engine other
  than the launchd menu bar runs (a `coswap auto` loop, the dashboard's live
  Auto-switch view, a `menubar --foreground`): deleting its ownership record
  would leave it unable to hand its pin back. Claude Swap has no pins and no
  such refusal. launchd is asked only when an engine is live.

- `fsutil.read_text_with_retry` retries a Windows read that `open()` reports
  as `EACCES` (`fsutil._transient`), and every reader of the data root's
  files goes through it. Claude Swap's rule looks only at `winerror`, which
  `os.replace` sets but `open()` does not (it reports only the C runtime's
  errno), so its read retries never fire; Windows CI showed the engine's
  state file read as `[Errno 13]` while a thread replaced it.

Not ported, with the reason (also in "Not applicable to Codex"): the spend
row, the per-model windows and "Show model limits in title"
(`title_scoped`), the `rejected (!)` setup-token segment, the re-login expiry
note on account rows, "From setup-token…", "Refresh current credentials",
the Keychain alert (`CredentialReadError`), and `SnapshotSource`'s
reconciliation with the previous take and `refresh_plans` (the store here never
serves an older reading than one it served, sentinels are re-derived on every
pass, and a plan comes with each usage reading).

Verified: the helpers against Claude Swap's goldens; the menu for no account,
one and many (disabled, needs sign-in, an expired token, a `coswap run`
session); each click on a fixture pool; Add's command run through `/bin/sh`
with awkward paths; the history from real log lines of `coswap switch` and an
engine switch; every Settings item; each event kind's notification; every stop
path's hand-back on a fixture pool with a live engine (Quit, the toggle, a
threshold restart, an interval change that must not restart, `terminate`, an
engine thread that crashed, a signal that outlasts the wait), `EngineBusy`
against a second owner and the run-session guard, the toggle off and on while
the old engine is mid-tick, a menu switch that must wait for a pending
hand-back; SIGTERM, SIGHUP and SIGINT against `menubar.run` in a child process
whose main thread is stuck in C with the signals masked (and one whose main
thread runs Python), and a SIGKILLed child recovered by the next command; the
rumps binding and `coswap menubar --foreground` against a fake rumps; and
`purge`'s order against a fake launchd. Not verified here: the real rumps and
AppKit (the GUI never starts in development), real notifications, and the
signal path under Cocoa's run loop; RELEASING.md's manual macOS check covers
them on the release machine. The binding was checked against rumps 0.4.0's
source, read as text from uv's cache (never imported): the subclass's names
clash with nothing `App` or its NSApp delegate uses (the delegate reads only
`_menu`, `_quit_button`, `_title`, `_icon_nsimage` and `_name` from the
instance), and `Menu.add(None)`, `clear`, the `menu` setter (an update that
appends), `Timer` (including its interval setter, a no-op while running),
`alert`'s return values, the callback registry and the two events behave as
`tests/rumps_fake.py` models them.

### Refused logins (2026-12-12)

The usage endpoint's 401, 402 and 403 are told apart by the code in the error
body: a revoked login, a deactivated workspace or account, or an unexplained
401. The usage store keeps the refusal with a fingerprint of the credential it
refused (docs/ARCHITECTURE.md, "Refused logins").

Deliberate differences from Claude Swap:
- Claude Swap trusts the last good reading through any failure (for up to an
  hour, `TRUST_MAX_AGE_S`). Codex Swap still does for every other failure, but
  never for a refusal of the login: the decision value is then the refusal, a
  sentinel, however recent the reading. On Dec 5 the auto-switch engine
  trusted an old "0% used" reading of a login whose every check answered 401
  `token_revoked`, and switched onto it again and again.
- Claude Swap's failure backoff tops out at 600 s, so a revoked login is asked
  every ten minutes indefinitely. Codex Swap asks a definitively refused login
  nothing until the pool row's credential changes (a new sign-in or a
  router's refresh). An unexplained 401 is asked again after 30 minutes, 2
  hours and 6 hours, and then counts as revoked.
- `list`, `status`, the dashboard and the menu bar show the refusal with its
  fix and the server's code instead of the last reading. `--json` adds the
  `usageStatus` values `workspace_deactivated` and `account_deactivated`
  (a revoked login is `relogin_required`) and the field `usageErrorCode`.
- Like the engine, `switch` (rotation, `next-available` and `best`) never
  picks a definitively refused login. Bare rotation reads the usage store for
  it, without a request.
- A live engine does not refresh an expired token whose credential the usage
  endpoint refused for good. Only a new sign-in, or a router's refresh, brings
  the login back.

### Dead logins (2026-12-12): the refresh and router layers

A pool login that can no longer refresh is now recognized the way the
official Codex CLI recognizes its own, and never reaches Codex as a 401.
Deliberate differences from codex-multi-auth 2.26.2, each checked against
the oracle in `compat/`:

- **Refresh classification.** codex-multi-auth decides whether a refused
  refresh invalidated the login by its phrases alone
  (`isTokenInvalidationError` on the body), and whether to retry by status.
  Codex Swap follows codex-rs (`login/src/auth/manager.rs`): the codes
  `refresh_token_expired`, `refresh_token_reused` and
  `refresh_token_invalidated` are permanent at any status (read from the
  `error` string, `error.code` or a top-level `code`, in any case), and so
  are any 401 and `invalid_grant` on a 400. A 403 is permanent only with one
  of those codes (`invalid_grant` included), since a bare 403 can be an edge
  proxy's challenge. 429 and 5xx are transient, even when the body holds a
  phrase. Anything else keeps the phrases. A permanent failure is marked with
  upstream's field names and the code that said so (`authInvalidationErrorCode`
  is one of those codes, else `token_invalidated`): upstream's loader keeps any
  code, and its selection gate reads only `authInvalidatedAt`.
  `tests/test_refresh_oracle.py` shows a `refresh_token_reused` row skipped as
  invalidated, as a `token_invalidated` row is, and pins both sides' writes
  where they differ: a 400 `invalid_grant`, a 401 `refresh_token_reused`, a
  400 `refresh_token_expired` and a 403 `invalid_grant`, which upstream only
  cools down for 30 s, and a 429 or 5xx with a phrase, which upstream marks.
  Only those codes reach the pool or the log line (slot, status and code);
  the body never does.
- **The re-read before marking.** Upstream compares the credential in its
  in-memory manager (`credentialChangedWhileRefreshing`). When another holder
  rotated it, or a new login replaced it, during the refresh, upstream marks
  nothing and returns the newer credential if it is usable. The port re-read
  the row inside the pool transaction and wrote nothing, but still raised
  "invalidated". The router then skipped, and the engine quarantined, a login
  another holder had just rotated. Now a refusal marks the row only while it
  still holds the refused refresh token (and the access token and expiry
  sent with it). Otherwise it hands back the saved credential when usable,
  else a retryable error, as a successful refresh does.
- **The non-401 answer.** Upstream answers a token invalidation, from the
  backend or from the refresh endpoint, with a 401, and does not rotate. That
  stops cascade invalidation (presenting each account's token in turn from
  one IP, right after a revocation), and lets the client prompt for a new
  login. On other routes it marks and rotates as for Responses, except
  transcription, whose 401 it forwards. Codex, though, answers any 401 by
  re-reading and refreshing its own `auth.json` login and retrying, up to
  about six times a turn, which spends the user's own login over a pool
  account's problem.
  - On a backend 401 that invalidates the login, Codex Swap matches upstream
    on no rotation and differs only in the status code. It marks the account
    as upstream does, and the request ends there on every route, pinned or
    automatic: no other account's token is presented for it. The answer is a
    400 that Codex shows and does not retry: `Account N (<email>) needs
    sign-in — run coswap add N`, plus `. Your next request uses another
    account.` in automatic mode when the mark was saved and another account is
    eligible. N is the account's slot in a read made after the mark. The next
    request skips the account through `authInvalidatedAt`, as upstream's
    selection does. `tests/test_router_oracle.py` runs both routers on two
    revoked logins: each presents one token per request, marks it, and sends
    the next request to the other account, upstream answering 401 and Codex
    Swap 400.
  - A plain 401 (no invalidation) still cools the account down and moves an
    automatic-mode Responses request to the next account, at most four per
    request. A route that goes to its account once answers the pool's 429.
  - A pin whose login needs sign-in, marked before or refused at its refresh,
    gets the same 400. Any other unavailable pin keeps its 429. A session's
    forced pin answers the same 400 where upstream answers 503.
  - A refresh the token endpoint refuses for good (the classification above)
    ends an automatic-mode request the same way, as upstream's does: no other
    account's token is presented right after a revocation. A failed refresh
    that revoked nothing still moves the request on to the next account: a
    transient failure, an interrupted refresh's lease, or Codex's own login.
    `tests/test_proxy.py`
    `test_a_refresh_refused_for_good_ends_an_automatic_request_without_another_account`
    covers it.
  - Upstream's 401 body (`buildTokenInvalidationBody`) is no longer ported.
- **The orphaned-lease message.** Upstream waits on a lock it may never
  steal, then reports `coordination_error`. For a lock whose owner died
  mid-refresh it does so forever: that lock blocks the token until the next
  login. Codex Swap waits the same and never steals. When the wait ends on a
  lock past its `expiresAt` whose owner pid is gone (`sessions.pid_alive`), it
  reports `lease_orphaned`, "a refresh was interrupted — sign in again", and
  writes nothing to the pool. A live owner (even one reusing the pid), an
  unreadable payload or a pid out of range is still "busy". The live engine
  quarantines that login (`lease-orphaned` in the usage store, with its
  note), and the router treats it as needing sign-in. The oracle test shows
  upstream reporting "blocked" on the same lock, and both sides leaving it.
- **The shared-token refusal.** Upstream's native-login sync copies Codex's
  own login into its matching pool row, after which Codex and the pool hold
  one single-use refresh token, and whichever refreshes first leaves the
  other with a spent one. Codex Swap never refreshes a row whose refresh
  token is Codex's own: it reads `auth.json` (`CODEX_HOME`, else `~/.codex`;
  the router passes its own Codex home), never writes it, and compares
  SHA-256 digests. A match is refused before any lease or request, with
  reason `codex_login` and "this login is also Codex's own sign-in; Codex
  refreshes it, so Codex Swap won't", and nothing is written. The refusal is
  logged once per credential (per process), not per retry. A Codex login
  kept in the keyring has no `auth.json` to compare. It shows where it
  matters:
  - A pin answers 400: `Account N (<email>) is also Codex's own sign-in,
    which Codex refreshes itself; sign it in again with coswap add N to give
    the pool its own login.`
  - In automatic mode the account is skipped for that request, like a plain
    auth failure: nothing was revoked, so there is no cascade to stop. When
    no account is left, the pool's 429 names it as `codex-own-login`.
  - The live engine quarantines the login, like `invalid_grant`, until its
    credential changes (`codex-login` in the usage store, with its own note
    in place of "refresh-failed" and "network?").
  - `import`'s auto-heal does not count that quarantine as a dead token: the
    login still works.

Verified: the classification table, a 403 with and without a code, the
marks and cooldowns each answer writes, the log line, the re-read (a rotated
token is never marked and its credential is used; one still saved is
marked), the shared-token refusal with a fixture `CODEX_HOME` (and a Codex
home passed in), logged once per credential, with its pinned 400, automatic
skip and engine quarantine until a new sign-in, the orphaned lease (a dead
owner past its lease, a live one, and the uncertain locks, each left in
place), the engine's quarantine of an orphaned lease, and the router never
answering a pool problem with a 401 on any route, pinned or automatic,
including when every account fails. A login invalidated mid-request ends
that request, named by its slot after a reorder, and the next request skips
it through `authInvalidatedAt` alone. The oracle shows upstream keeping and
skipping a `refresh_token_reused` mark, and ending a request at a revoked
login as Codex Swap does.
Tests also lock in that a capacity 429 and an in-stream
`server_is_overloaded` event cost the account nothing and switch nothing.
Not verified: the token endpoint's real answers beyond the reused body quoted
above, and Codex's own reaction to the 400, which follows the codex-rs
reading above rather than a live turn.

### Not applicable to Codex

These Claude Swap features depend on Claude-only internals and are left out:

- setup-token and API-key accounts, and `autoswitch.includeApiKeyAccounts`;
- the macOS Keychain, `unclaimed` and the migration prompts;
- the `$$` spend row and per-model probes (`usage.headerProbe`,
  `usage.fableProbe`), with their scoped-window pauses;
- per-model `autoswitch.model`, unless `/wham/usage` starts reporting
  per-model windows (it does not today);
- `--token-status`;
- re-login expiry notes (Codex exposes no refresh-token expiry);
- `run`'s history and MCP sharing and `run.shareHistory` (Codex sessions
  already share one `CODEX_HOME`), with its `--no-share` and
  `--share-history`/`--no-share-history` flags, the session profiles and
  their Keychain entries;
- `run --require-session` and the same-account fast path it guards against (a
  session account always routes through its own forced pin, so there is no
  plain launch on the default login to refuse), and `run`'s API-key account
  refusal (`_ensure_not_api_key`; Codex Swap has no API-key accounts);
- the usage store's dead refresh-token quarantine (the store never refreshes
  a token: only a live auto-switch engine does, before asking it, and it
  quarantines a dead login itself) and its refused-credential stamps, whose
  Codex counterpart is the usage endpoint's own refusal ("Refused logins"
  below), and the organization-policy 403 classification;
- `add-token` and its `--email`, `unclaimed`, `list --token-status`, the
  `--model` filter of `switch --strategy`, and the login-expiry row under
  each account in `list` and `status`;
- moving session profiles and credential backups with `swap` and `move`
  (Codex Swap keeps neither; rows move whole in the pool);
- in `export` and `import`: API-key entries (`kind: api_key`), the slim
  `~/.claude.json` (`oauthAccount`) and the machine-shared MCP and device
  tokens beside `claudeAiOauth`, the Keychain, and the `uuid`,
  `organizationUuid`, `organizationName` and `added` entry fields (their Codex
  counterparts live in the row);
- in the auto-switch engine: API-key candidates and `active-api-key`,
  `--include-api-key-accounts`, `--model` with its per-model windows and the
  `config-warning` event for an unknown model name, the unmanaged-live-login
  hold, the Keychain and credential-store freshen refusals
  (`store-unmirrored`, `invalid_client`, `stash-unreadable`, `consume-busy`),
  the identity-conflict quarantine and `skip-live-login`;
- in the Auto screen: the re-login notes on "Next best" rows and the
  usage-sentinel rows (setup-token, API-key and re-login sentinels); accounts
  that cannot be pinned are left out of the list instead;
- the update check: Claude Swap's daily PyPI lookup (`check_for_update`), its
  cache (`cache/update_check.json`, reserved and unused here) and its retry
  after a failure, and the "newer version" notice after commands; Codex Swap
  is not on PyPI and makes no release lookup, so `updates.check` is a valid
  setting with no effect;
- `held_back_release_notice` and the release-cooldown parsing behind it
  (`_uv_cooldown`, uv's `exclude-newer`), which explain a PyPI release that a
  cooldown holds back;
- in the menu bar: `MenuBarSettings.title_scoped` and "Show model limits in
  title" (per-model weekly limits; `/wham/usage` reports none), the spend
  row's `$` segment, the `rejected (!)` segment of a refused setup-token probe,
  the re-login expiry note on account rows, the "From setup-token…" Add item,
  "Refresh current credentials" (it re-captures the live Claude Code login into
  its slot; Codex Swap keeps no copy of a live login, never copies Codex's
  login into the pool, and its routers refresh the pool's tokens in place, so
  there is nothing to re-capture; a dead login is signed in again with
  `coswap add <slot>`), the Keychain alert, `SnapshotSource`'s reconciliation
  and `refresh_plans`, and `_person_at_terminal`'s menu bar case (it keeps the
  Keychain migration from waiting for a permission window under launchd);
- in the dashboard: the Add menu's "From current Claude Code login" and
  "From a setup-token / API key…" (`AddTokenModal`), replaced by browser
  sign-in; the re-login notes the row fit drops first; the amber `Free` badge
  of a lapsed subscription; and the CLI printer's theme switch for captured
  command output (the dashboard runs no command).

## Risks, ranked, with mitigation
1. **Pool interop** (lock, schema, pending-auth, recordId). Mitigated by
   oracle tests against real upstream in CI, plus a concurrent stress test.
2. **Refresh-token races** (Phase 2). Mitigated by the exact lease protocol
   and an oracle interop test. Phase 1 never refreshes.
3. **Codex client contract drift** (Phase 2), including WebSocket transport
   and workspace backend origins. Mitigated by the Phase 0 capture gate, a
   supported-version check at launch, and a WebSocket gateway only if the 426
   fallback fails.
4. **SSE correctness and the replay boundary.** Mitigated by dedicated tests;
   `prepare()` is called only after the upstream status is known.
5. **Windows:**
   - `os.kill` kills processes, so liveness uses psutil
   - renaming onto an existing directory raises FileExistsError
   - Textual on conhost

   Mitigated by Windows CI and the oracle lock tests on Windows.
6. **Upstream moving past 2.26.2.** Mitigated by refusing writes on an unknown
   pool `version` (read-only mode) and keeping the oracle pinned.
7. **Python TLS and edge filtering on `/codex/responses`.** The usage
   endpoint is verified (200 from urllib and aiohttp), but the inference
   endpoint is not. Verified in Phase 2 by one approved real turn.

## Verification
- **Every phase:**
  - `uv run pytest` passes on the 3-OS matrix, including the oracle jobs.
  - Each new test fails without its change.
- **Phase 1, macOS:**
  - pty keyboard walk of all 8 actions on a fixture home
  - no-write proof (checksums)
  - real pool, read-only: list, status and Watch
  - interop: after a fixture-home `switch`, upstream `status --json` (the
    oracle) shows the pin and the bumped generation
  - any write to a real pool needs its owner's go-ahead at that time
- **Phase 2:**
  - the capture spike
  - the ported rotation test
  - stub-binary launcher checks
  - a real-home launch smoke that quits before any prompt
  - a switch between turns of a live thread (manual)
