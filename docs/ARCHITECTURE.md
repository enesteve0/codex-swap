# Architecture

Codex Swap is a Python package (`src/codex_swap`). It has no runtime dependency
on codex-multi-auth: it reads and writes that tool's account pool and runtime
files in their exact format, so both can run at the same time.

## Components

| Module | Responsibility |
| --- | --- |
| [`cli.py`](../src/codex_swap/cli.py) | Command parsing (Claude Swap's verb table, help and guards), the error contract, dashboard entry, and the terminal handoff for sign-in. |
| [`switcher.py`](../src/codex_swap/switcher.py) | The commands' operations, messages and JSON payloads: list, status, switch and its strategies, add, remove, enable/disable, the per-account settings, swap/move and purge. |
| [`accounts_meta.py`](../src/codex_swap/accounts_meta.py) | Per-account alias, threshold and priority in `accounts.json`, with Claude Swap's validators. |
| [`printer.py`](../src/codex_swap/printer.py) | Command-line colors (plain text without a terminal or with `NO_COLOR`). |
| [`tui/`](../src/codex_swap/tui) | The Textual dashboard, styled after Claude Swap's terminal UI: `app.py` holds the screens, navigation, worker threads, polling and the auto-switch engines' lifetimes; `autoview.py` the Auto-switch view; `modals.py` the confirmations and a failed action's output; `base.py` the screens' base; `widgets.py` the palette, usage bars, account cards and rows with their badges, and the menu rows' fit; `appearance.py` the terminal background probe for the auto theme; `codex_swap.tcss` the layout. |
| [`model.py`](../src/codex_swap/model.py) | Workspace labels, exact account references, selection rules, and pure pool edits. |
| [`backend.py`](../src/codex_swap/backend.py), [`local.py`](../src/codex_swap/local.py) | The interface the dashboard and CLI share, and its real implementation. |
| [`pool/`](../src/codex_swap/pool) | The shared pool: path resolution, normalization, serialization, the cross-process lock, and transactions. |
| [`runtime_state.py`](../src/codex_swap/runtime_state.py) | Read-only cached quota and routing state from codex-multi-auth's runtime files. |
| [`usage.py`](../src/codex_swap/usage.py) | Read-only usage requests, each ending in a reading or a classified failure (429, a refusal of the saved login, other HTTP status, network). |
| [`usage_store.py`](../src/codex_swap/usage_store.py), [`poll_policy.py`](../src/codex_swap/poll_policy.py) | The shared usage cache every surface reads, and the cadence that decides when an account is due. |
| [`pace.py`](../src/codex_swap/pace.py) | Weekly pace: expected use, the ahead-of-pace test, and straight-line projections. |
| [`autoswitch.py`](../src/codex_swap/autoswitch.py), [`autoswitch_pool.py`](../src/codex_swap/autoswitch_pool.py), [`lines.py`](../src/codex_swap/lines.py) | The auto-switch engine and its events, its view of the pool and the usage store, and the per-window switch lines. |
| [`auth/`](../src/codex_swap/auth) | Browser sign-in, token claims, and lease-safe token refresh. |
| [`launcher.py`](../src/codex_swap/launcher.py) | `run`: preconditions, the session account (named, or the directory's mapping), the argument guard, resume provider lookup, and the Codex child process. |
| [`sessions.py`](../src/codex_swap/sessions.py) | The registry of running `run` sessions with their session accounts, its liveness check, and the run-session guard. |
| [`mappings.py`](../src/codex_swap/mappings.py) | Directory to account mappings for `run` (`mappings.json`). |
| [`transfer.py`](../src/codex_swap/transfer.py) | `export`, `import` and `import-usage`: the export envelope, the import's checks and its one pool transaction, and adopting another machine's usage readings. |
| [`upgrade.py`](../src/codex_swap/upgrade.py) | `upgrade`: the install method (uv tool or pipx), the uv receipt's source, the package manager run, the build identity read before and after it in a fresh interpreter, and the running menu bar's restart onto a new build. |
| [`launch_agent.py`](../src/codex_swap/launch_agent.py), [`app_bundle.py`](../src/codex_swap/app_bundle.py), [`menubar.py`](../src/codex_swap/menubar.py) | The macOS menu bar (see [The macOS menu bar](#the-macos-menu-bar)): its launchd LaunchAgent, the wrapper app that gives it a bundle identifier, and the app: its display helpers, the menu model and actions (`MenuBar`), the live auto-switch engine it hosts, its signal handling and the thin rumps binding (`run`). |
| [`proxy/`](../src/codex_swap/proxy) | The loopback router that sends each Codex request through an eligible saved account. |
| [`data_paths.py`](../src/codex_swap/data_paths.py), [`settings.py`](../src/codex_swap/settings.py) | The data root for Codex Swap's own files, and `settings.json`. |
| [`logging_config.py`](../src/codex_swap/logging_config.py), [`json_output.py`](../src/codex_swap/json_output.py) | The rotating log and `--debug`; the `--json` envelope. |
| [`fsutil.py`](../src/codex_swap/fsutil.py), [`locking.py`](../src/codex_swap/locking.py) | Atomic 0600 writes and the file lock for those own files. |

The data root, settings, usage store, poll policy, pace, logging, JSON
envelope, command line, per-account metadata, the auto-switch engine, `run`'s
session mode, directory mappings, the run-session guard, the transfer
commands, `upgrade` and the macOS menu bar are ported from Claude Swap 1.2.0 with the closest
Codex equivalent; each ported module names its source. The dashboard and CLI use the same backend
interface, so dashboard tests substitute a fixture backend. Pool, runtime, sign-in, refresh, and router tests
run against a temporary home. Compatibility tests also run the pinned
codex-multi-auth release from `compat/` as an oracle, so each shared format and
protocol is checked against the real implementation.

## Account state and control flow

The saved pool is codex-multi-auth's, normally
`~/.codex/multi-auth/openai-codex-accounts.json` or the directory in
`CODEX_MULTI_AUTH_DIR`, found with codex-multi-auth's own resolution rules. The
app keeps no separate credential database.

Every write follows codex-multi-auth's storage transaction: take the
`<pool>.write-lock` directory lock (which codex-multi-auth's router also takes),
re-read the pool inside the lock, apply the change, then write a journal, a
temporary file, and rename it into place. Reads honor the reset marker, use the
journal only when the pool file is missing, and apply rotated credentials from
the pending-auth journal. An unreadable pool fails closed: nothing is written.

A displayed row carries a reference made of its record identity and its
current workspace. Record identities use codex-multi-auth's derivation, so a
reference survives that router assigning a stored `recordId`. An edit matches
the reference inside the transaction before saving. A pin follows its account
when another row is removed, and disabling or removing the pinned entry clears
the pin. Edits that change the selection advance the affinity generation so
running routers apply it. Edits that only move rows leave the generation alone
(see [Pool reorders](#pool-reorders)). The auto-switch engine has two edits of
its own (`autoswitch` and `restore-auto`, see
[The auto-switch engine](#the-auto-switch-engine)).

Sign-in runs in the plain terminal after the dashboard exits. Each sign-in that
saved a login asks `Add another account?` there, as `coswap add` does, then the
dashboard comes back with the last result as a notification. A new entry gets the record identity the
router would derive; selection, pin, and generation are left unchanged. Display
and script output contain only account labels, health, selection, quota
projections and, in `list --json`, the server-side account and workspace ids;
never a token or a record id.

### Pool reorders

`model.swap` exchanges two entries' slots and `model.move` moves one entry to
a slot, shifting the entries between. Inserting a new entry at a slot is the
login write's append followed by a move. `coswap move a N` is a swap with the
entry at N, since every slot from 1 to the pool's length is taken.
`add --slot N` over another account (`model.replace`) removes that account by
`mutate`'s rules and moves the signed-in entry to N in one write. Each write
goes through the pool transaction and re-matches every target by its
reference first. The rows move
whole, with their record identity and rate-limit markers. The pin, the active
index and every family cursor are remapped so they name the same entries as
before.

A reorder never advances `affinityGeneration`. Neither does removing an entry
above the pinned one. The pin keeps its account there and only its index
shifts. Removing the pinned entry, an entry below it, or any entry without a
pin still advances it.

The reason is a codex-multi-auth router that was already running. Its account
manager from before the write can still save afterwards: a request that
started earlier finishes, or a debounced save fires. Every save merges by
identity under the pool lock, so the pin and cursors survive, except in one
case. When the generation has advanced, that save first reads the new pin
from disk (`applyManualSelection`) as an index into its own, older account
list:
- a swap or move hands the pin to the account that used to sit at the new index;
- a removal above the pin hands it to the entry above;
- an insert before a pin on the last row drops it.

Session affinity, which that router keeps by index, needs no bump either: the
router clears it whenever the account list changes. One race remains, and it
does not depend on the generation. If the router serves another request
before an older request finishes, the older request re-remembers its session
against its account's pre-reorder slot. In automatic mode that session's next
request then goes to whichever account holds that slot now.

Codex Swap's own router re-reads the pool on every request and never reads the
generation. Within one request it follows each account by identity: the
cursor move after an account serves out of turn, every marker, and the skip
reasons a 429 reports, which are placed at each account's slot in the latest
read.

`add --slot` over another account (`model.replace`) removes the occupant and
moves the signed-in entry in one write. While a pin survives it, the pin keeps
its account and only its index can move, so the write leaves the generation
alone, as a reorder does. Without that, signing in again to an account above
the pin with `--slot` naming an account below it would advance the generation
(the removal's own rule below the pin) and shift the pin's index, and a manager
loaded before the write would pin the account that sat there. Overwriting the
pinned entry drops the pin and keeps the removal's bump.

`tests/test_reorder.py` checks this against codex-multi-auth's real router, in
the provider mode `codex-multi-auth codex` uses and in the app router's native
mode. One request is held at a fake upstream while the reorder is written. It
finishes before the router's next request, as when one Codex session streams
a long turn while the user reorders. The router's save log shows that its
pre-write manager saved after the write. Without the bump, the pin and cursors
keep their accounts. With the bump, which the control tests add, the pin moves
or disappears. If the router serves another request first, it rebuilds its
manager and redirects the held request's saves to the new one. In a pinned
pool no stale save happens at all then; in automatic mode the held request
still saves its cursor through the old manager, by identity.

### Moving accounts

`transfer.py` ports Claude Swap's `export` and `import`. An account's login is
its pool row, carried in place of Claude Swap's credentials and config.
`export` reads the pool as every reader does (the pending-auth journal
included), so a credential a router rotated but could not save is the one
exported. By default each row keeps its login fields (`transfer.LOGIN_FIELDS`);
`--full` keeps the whole row. Both carry the resolved record id, because a
legacy row's derived id hashes its refresh token and an imported row would
otherwise lose its identity, and its alias, when the token rotates. Codex's
`auth.json` is never read. The file is written with `fsutil`'s atomic 0600
write, which for this user-typed path replaces a symlink instead of writing
through it.

`import` validates everything before it writes: Claude Swap's checks on each
entry, the row's fields against codex-multi-auth's account schema types, and
the row through `schema.normalize`; two entries for one account (by the
matcher below) fail it too. Then one pool transaction applies the entries in
file order:

- Each row is matched with `schema.find_matching_index`, the identity a
  sign-in is matched by (account id and email; else the email when it names
  one account id; else the refresh token; else a unique account id), against
  the pool as the earlier entries left it. The email alone never matches an
  email that has several workspaces.
- The write is the login write, `auth.login.write_login`, the core
  `apply_login` uses for a sign-in. A new row is appended with the exported
  record id, `addedAt`, selected workspace and enabled flag. An existing row
  takes the file's login and is enabled, as an untargeted sign-in leaves it
  (so the file's `enabled: false` can never leave the pin on a disabled
  account), and keeps its other fields (rate-limit markers, cooldowns,
  `lastSwitchReason`) and the local enabled flags of its workspaces. The
  pin, every cursor, `activeIndex` and `affinityGeneration` stay as they
  were. A new row never displaces another (Claude Swap's import never
  displaces an occupant either), so an import is no reorder.
- A fresh home, decided on the pool the transaction read (no accounts), starts
  at the file's active account, Claude Swap's `activeAccountNumber` seeding:
  when it is an integer (not a boolean) naming an entry's `number`,
  `activeIndex` and every family cursor point at the row that entry was
  written to. Never the pin (the file carries no mode, and a pin has no 429
  fallback) and never the generation. Codex Swap's router starts there;
  codex-multi-auth's router picks automatically by its hybrid score (health,
  tokens, time since use and a per-process offset, `rotation.js`
  `selectHybridAccount`), which no cursor enters, so its first pick can be
  any account (`tests/test_transfer_oracle.py`).
- An overwritten row keeps its identity: a legacy row without a stored record
  id first stores its derived id, as a refresh does, since that id hashes the
  token about to be replaced. An `auth-failure` cooldown on a written row is
  cleared, as the routers clear it when they adopt a rotated credential.
- The result must normalize to as many rows as it has, and no written row may
  share its identity with another row. A row the dedupe would merge on the next read would
  silently vanish, and two rows with one identity could not be told apart by
  any edit, so such an import fails and nothing is saved.

**Auto-heal.** Without `--force`, a matched row is replaced only when its
current refresh token is known dead, decided inside the transaction on the row
as it is then: `authInvalidatedAt` (a refused refresh, or the router's
invalidation), or an auto-switch quarantine entry whose fingerprint (the
SHA-256 of the refresh token) is that row's current token. A quarantine for
being Codex's own login does not count: that token still works. A quarantine read
before the transaction can therefore never condemn a token that a refresh
rotated meanwhile. After the transaction, the written accounts' quarantine
entries are released (under the state lock, never inside the pool's) and their
failure state in the usage store is cleared: Claude Swap's `clear_dead_token`.
Aliases then go into `accounts.json` by the identity each row was written
with, re-checked for uniqueness under its lock. A corrupt `accounts.json`
refuses the import before the pool is touched.

A refresh in flight on an overwritten login, holding its lease, finds when it
lands that the row's refresh token is no longer the one it spent. The refresh
write then skips the row, as it does after a new sign-in
(`refresh._persist_success`, `_persist_failure`), so neither its rotated token
nor its failure lands on the imported login, and the refresh hands back the
imported login instead.

`tests/test_transfer_oracle.py` loads the pool after new rows, a `--force`
overwrite and an auto-heal in codex-multi-auth, compares each row's identity
(upstream's resolved record id and the selected workspace) and the selection
fields, and has upstream's router serve the pin with the imported login. It
also imports a new row and a `--force` overwrite of the pinned account while
upstream's router is already running (the reorder gate's held request): the
router's pre-write manager saves after the import, merging by identity, and
the appended row, the imported login and the selection all survive; the next
request goes out with the imported access token, pinned or automatic.

## Usage data

**Selected** uses the pin, then the Codex cursor, then the active index.
Cached quota and **Last routed** come from codex-multi-auth's runtime files:
the quota cache, reset-credit readings, the runtime and app status files, and
inference activity, read without locking or writing. **Last routed** falls back
to the account with the most recent recorded inference.

### The usage store

Every surface reads usage through one shared cache,
`<data root>/cache/usage.json`, ported from Claude Swap's usage store. Rows
are keyed by `model.key(ref)`, the record identity and workspace, so a reorder
or a token refresh keeps an account's history. Each row holds:

- the last good reading, with its window lengths and the plan the response
  named (`plan_type`);
- when it was fetched and last attempted;
- the error kind, the failure count and the backoff deadline;
- when the endpoint last answered 429;
- the next-due plan and its interval;
- a bounded claim while a request is in flight;
- a hold (`heldUntil`) while another machine's readings are adopted;
- for a refusal of the saved login, the server's code and a fingerprint of the
  credential it refused (see [Refused logins](#refused-logins)).

It never holds a token, a header or a response body. Writes are atomic,
0600, and made under `cache/.usage.lock`; network requests never run while the
lock is held. A pass first claims the accounts that are due in one locked
step, then fetches them, then records the outcomes fenced by their claims. A
second process skips an account another one is fetching, and a crashed
process's claim expires after 90 seconds.

A pass asks only for accounts whose credential allows a request. A disabled,
invalidated, expired or missing credential makes no request; it reads as that
state over the stored reading, and the pass never writes its row. (A live
auto-switch loop refreshes an expired account first; a failed refresh is
recorded on that row as a failed read with backoff.) A request is a read-only
GET of `/wham/usage` with the entry's saved access token, at most three at a
time, each launched 0.25 seconds after the previous one, with bounded
timeouts. The response's user and workspace must match before its quota is
accepted. A failed request is classified as a 429, a refusal of the saved
login (a 401, 402 or 403, see [Refused logins](#refused-logins)), another HTTP
status, a timeout, a network or certificate failure, an unreadable body or an
identity mismatch. A failure updates the error and backoff fields and keeps the
last good reading.

Readings are placed by the window length the workspace reports: up to six
hours is the five-hour window and six days or more is the weekly window.
A reading without a length keeps its reported position. A reading of any
other length is omitted rather than shown under the wrong label.

When an account is due (`poll_policy.py`, Claude Swap's numbers):

| Rule | Value |
| --- | --- |
| Served from the store without a request | younger than 180 s |
| Normal floor | 180 s |
| Urgent: the selected account rising at least 1 point within 15 points of its switch line | 60 s |
| Ceilings while usage is not moving | 300 s for the selected account, 600 s for the others (which start at 300 s) |
| Exhausted account | 600 s |
| Movement of at least 1 point | halves the interval; no movement multiplies it by 1.5 |
| Jitter | ±10% |
| After a 429 | floor 360 s, growing ×1.5 up to 1800 s, for 3600 s after the hold ends |
| Never later than | the next window reset plus 60 s |
| Failure backoff | 30 s × 2^(n-1), capped at 600 s; `Retry-After: 0` on a 429 waits 300 s; a longer 429 `Retry-After` gets 900 s on top, up to 4500 s |
| A refused login (`auth-revoked`, `workspace-deactivated`, `account-deactivated`) | no request until the pool row's credential changes |
| An unexplained 401 (`auth-unknown`) | 30 min, then 2 h, then 6 h; the next one counts as `auth-revoked` |

A reading is trusted for switch decisions for 300 s, for up to 3600 s while
its account is failing or waiting on its plan, and a reading kept through a
429 until its earliest window reset, at most 7200 s; never while the usage
endpoint refuses the account's login. The switch line comes
from `autoswitch.threshold` and `autoswitch.weeklyThreshold` in settings; the
urgent rule applies to the selected account (the pin, else the router's
cursor).

`Backend.usage` runs one pass and returns, per account, the stored reading
merged with codex-multi-auth's cached quota by the newer observation time.
`list`, `status` and the switch strategies read the same pass
(`LocalBackend.account_usage`); `status` lets only the selected account be
fetched. Their decisions and `--json` use the store's decision value (a reading
recent enough to trust, or the cached quota when that is newer and recent),
and the plan badge is the stored reading's `plan_type`. A switch pulls the new
account's next reading forward to the selected account's floor (Claude Swap's
`_replan_new_active`).
Only codex-multi-auth writes `quota-cache.json`, while it routes; Codex Swap's
own router never does. A reading whose latest request failed is marked stale.
`pace.py` computes weekly pace from a stored reading at its own observation
time: the expected share of the window, "ahead" at 15 points over it, hidden
for 24 hours after a reset, plus a straight-line exhaustion time and whether
the window lasts to its reset.

### Refused logins

A 401, 402 or 403 from `/wham/usage` is told apart by the code its error body
names (`usage.classify_auth`): `error.code` when `error` is an object, `error`
when it is a string, `detail.code`, or a top-level `code`. Only an identifier
is taken as a code. The body is read up to 64 KiB, parsed and dropped: only the
kind and the code are kept or logged.

| Kind | Response | Shown as |
| --- | --- | --- |
| `auth-revoked` | `token_revoked` or `token_invalidated`, or a body that says the token was invalidated (the phrases `auth/refresh.py` judges a refused refresh by) | Needs sign-in — coswap add N |
| `workspace-deactivated` | `deactivated_workspace`, on a 402 or 403 | Workspace disabled |
| `account-deactivated` | `account_deactivated`, `account_suspended` or `account_deleted` | Account deactivated — sign in again with coswap add N |
| `auth-unknown` | any other 401 | Login refused |

A 402 or 403 without a known code stays `http-<status>`, an ordinary failure
with the usual backoff, since a 403 can be an edge proxy's challenge page.

The store keeps a refusal with the credential it refused: the first 16 hex
digits of a SHA-256 of the row's access and refresh tokens
(`credentialFingerprint`, never the tokens), the server's code
(`lastErrorCode`) and, for an unexplained 401, how many came in a row
(`authFailures`). The fields are optional, so a `usage.json` written before
them still loads, and the schema version stays 1. Every pass compares the
stored fingerprint with the current pool row's:

- While they match, the refusal stands. The first three kinds stop every
  request: `_row_eligible` refuses the claim, for each surface's pass, the
  engine's reads and its refresh of an expired account alike. An unexplained
  401 waits 30 minutes, then 2 hours, then 6 hours, and the next one counts as
  `auth-revoked`. A timeout or a 5xx in between keeps the refusal and backs
  off as usual.
- Once they differ, a new sign-in or a router's refresh has replaced the
  credential. The refusal, its count and its wait are dropped as the row is
  read, and the next pass reads the account.

A standing refusal is never trusted for a decision, however recent the
reading: the decision value is the kind (`UsageEntry.auth_failure`), a
sentinel. The three definitive kinds are also the account's sentinel. They
take the place of an expired token, but not of a disabled account or the
pool's own sign-in mark. As a result:

- The engine never picks such a login, because its headroom is unknown.
- An active account with one fails over after `autoswitch.unhealthyTicks`
  ticks, instead of the expired-token idle-hold.
- `switch` (rotation, `next-available` and `best`) skips the definitive kinds.
- The Auto-switch view's Next best lists every refused login last.

`list`, `status`, the dashboard's cards and rows and the menu bar show the
state, its fix and the server's code. `--json` gives the `usageStatus`
(`relogin_required`, `workspace_deactivated`, `account_deactivated`, or
`unavailable` for an unexplained 401), `usageError`, `usageErrorCode`, and
`usageRetryAt` while a retry is planned. A refusal lives only in Codex Swap's
`cache/usage.json`: polling never writes the pool.

### Readings from another machine

`coswap import-usage` ports Claude Swap's: it adopts another machine's
`list --json` readings (`UsageStore.adopt`). Record identities differ between
machines that signed in separately, so a row is matched on the ids the server
gave the account instead: the email, the `accountId` and the selected
workspace id, which `list --json` carries as `accountId` and `workspaceId`. An
email with several workspaces never matches on the email alone. A reading
replaces the stored one only when it is newer, by `usageAgeSeconds` on this
machine's clock; its window lengths come from `fiveHour` and `sevenDay`, its
plan from the row's `plan`, else the stored one. The fetch state stays.
`--hold S` stamps `heldUntil`, bounded by the reading's earliest reset and an
hour after it was taken: `_row_eligible` and `due_candidate` then keep the
account from every collector (each surface's pass, `f`, the engine's scheduled
and escalation reads and its refresh of an expired account), and the held
reading stays trusted for decisions. While the hold lasts, an expired saved
token is no sentinel (Claude Swap's collector skips the expiry for a held
account too): the held reading is what the account waits on.

### The dashboard's tick

Like Claude Swap's app, the dashboard ticks every three seconds. On the main
menu, Switch account and Watch accounts, a tick re-reads the snapshot and runs
a usage pass in a worker. The store decides whether anything is fetched, so
most ticks make no request. Only one pass runs at a time; while a slow pass
runs, ticks still re-read the snapshot. The newest snapshot read wins. Watch
shows "refreshing 4s" once a pass has run a whole tick (see Dashboard). `f` asks the next pass
to also fetch readings older than 180 s before their plan; backoff and 429
holds still apply. On Auto-switch view the engine is the only fetcher, so a
tick re-reads the snapshot and reads the store without fetching
(`Backend.usage(store_only=True)`, Claude Swap's store-only lane); leaving the
view brings back the normal pass. Ticks stop when the dashboard quits and
before it hands over to sign-in.

Cards show the merged reading. They keep a usable prior reading, dimmed as
stale, when a request fails. When codex-multi-auth's cached quota is the newer
reading, `Backend.usage` still carries the stored reading's plan, with that
reading's time (`Quota.plan_at`), so the plan badge matches `coswap list`.

## The auto-switch engine

`autoswitch.py` is Claude Swap's engine, ported for Codex's five-hour and
weekly windows: the per-window switch lines (`lines.py`), per-account
thresholds and priorities from `accounts.json`, the proactive, at-limit and
failover triggers, the cooldown, the hysteresis margin, the all-above-the-line
margin and the no-return bar, the four strategies, its cadence (one alternate
reading per tick, every candidate when a switch is near) and its events. It
reads usage only through the usage store. `autoswitch_pool.py` is its view of
the pool, the Codex counterpart of the switcher Claude Swap's engine composes:
one pool read per tick, accounts named by identity (`model.key`), and slot
numbers only in events. `coswap auto` runs it as a loop or as one tick
(`--once`); the dashboard's Auto-switch view runs it in a thread while the view
is open (see [Dashboard](#dashboard)), and the macOS menu bar runs it live in a
thread while its auto-switch is on (see [The macOS menu bar](#the-macos-menu-bar)).

**Switching moves the pin.** The active account is the selected one (the pin,
or the router's codex cursor in automatic mode). A switch is `model.mutate`'s
`autoswitch` op in one pool transaction: like a manual `switch` it pins the
target, points `activeIndex` and every family cursor at it and advances the
generation, but it keeps the router's rate-limit markers, refuses a target
that is not Ready or that the router would skip (`model.unroutable`, which
checks `proxy.policy` for both the codex family and the Responses family that
a usage-limit 429 marks), and writes `lastSwitchReason: "best"`. Candidates
pass the same check. A marker, cooldown or sign-in problem on the pinned
active account is an at-limit trigger at once, judged by the router's own rule
for a pin (`policy.pin_skip_reason`: its short network-error cooldown still
lets a pin through, so a network blip does not move the pin). In automatic
mode the router handles its own markers. Before a live switch, a target whose token expires
within ten minutes is refreshed through `auth.refresh.ensure_fresh` (the
shared lease); only a refresh token that cannot be refreshed here quarantines
it (refused for good, locked for good by an interrupted refresh's lease, or
also Codex's own login; see [Token refresh](#token-refresh)), and the
quarantine is released when a new sign-in changes the token. A dry run never refreshes, because a refresh writes
the pool.

**Expired candidates are refreshed before they are read.** Neither router
refreshes an account it is not using, and a live loop's pin keeps both on one
account, so after about ten days every other account's saved token has
expired. Claude Swap's collection refreshes an expired inactive account before
reading its usage. The engine does the same, but only in a tick that may write
the pool: live, with no other live loop owning the pins.

Each phase of a tick's collection first refreshes the expired accounts it is
about to fetch: the due candidate or held-account pick, the escalation set,
and the consume-first refetch. `PoolSource.refresh_expired` takes them one at
a time:
- It claims the account in the usage store exactly as the read will claim it,
  so only an account the read would fetch is refreshed. The claim stamps the
  attempt.
- It freshens the account through `ensure_fresh` under the shared lease, and
  puts the new credential in the tick's snapshot, so the read uses it.
- It settles the claim. After a refresh the claim is released for the read.
  A refresh token that cannot be refreshed here is recorded as a failed read
  (`invalid_grant`; `lease-orphaned` for a lease an interrupted refresh left
  behind; `codex-login` for Codex's own login), and the engine quarantines the
  account with its event, as at a switch. A held lease
  or any other failure is recorded as a failed read (`lease-busy`,
  `refresh-failed`):
  the account stays `token-expired` this tick, and the usage store's backoff
  spaces out the retries. A `coswap run` session's account is released
  untouched.

So a candidate that cannot be refreshed never takes every tick's one poll from
the others. A dry run, or a `--once` run while a live loop owns the pins,
refreshes nothing. There the `token-expired` sentinel keeps the candidate out
of the due rotation, since nothing could read it.

The engine never refreshes the active account. Claude Swap leaves it to the
CLI that owns it; here the router refreshes it on its next request, and until
then the engine holds (the idle-hold). `list`, `status`, Watch and the
dashboard never refresh.

`tests/test_autoswitch_gate.py` checks both ops against codex-multi-auth's
real router through the staged stale save of the reorder gate. After the
router's pre-write manager saves, the pin names the engine's target and the
next requests go there. A request the router rotated before the write merges
in by identity (its family cursor and a `rotation` stamp on the account it
served); the pin decides routing either way.

**The pin a live loop owns.** A pin has no 429 fallback and Claude Swap has no
automatic mode, so a live loop records in `autoswitch_state.json`, under
`.autoswitch_state.lock`:
- its engine id and pid;
- a heartbeat with the longest gap it may leave (the longest sleep plus a tick
  budget);
- the account it pinned;
- the mode before its first pin, and the earlier pin if there was one.

At that first pin, "before" is read from the pool inside the `autoswitch`
transaction. The record is written, marked pending, before the pool write and
confirmed after it, so a crash between the two stays recoverable. A later
switch keeps the first "before". If the pool's pin stops naming the engine's
account, ownership ends and the next switch records "before" afresh.

When the loop stops, on any path (Ctrl-C, SIGTERM, SIGHUP, an exception, or
the API's `stop` or `set_live(False)`), it acts only if it still owns the pin
and "before" was automatic. Then `restore-auto` clears the pin, points every
cursor and `activeIndex` at the account it last chose, and advances the
generation, all in one transaction re-matched by identity. A pin that
replaced the user's pin stays. The gate shows the router's stale save keeps
the cleared pin cleared.

Every command except `help` and `--version` first checks for a dead owner
(`recover_dead_owner`), inside a `coswap run` session too, where the
run-session guard may then refuse the command itself (see "Codex Swap's own
files"). It reads the state file without a lock, so with no
file or a live owner nothing is created or written. For a dead owner it does
what that loop's stop would have done. An owner is alive only while its pid
is alive and its heartbeat is within the gap; in the same process, only while
its engine is running. A reused pid therefore cannot keep a dead loop's pin.
A new live engine that finds a dead owner whose pin is still in place takes
over its "before".

Only one live loop owns pins at a time: a second one refuses to start. A
`--once` run never records ownership; while a live loop runs it writes no pool
(not even a refresh) and reports `another-engine-live`. Dry runs always run.
The cooldown and last-switch data are shared through the locked state file,
so two engines never double-switch on a proactive trigger. Lock order is
always the state file's lock first, then the pool's.

## Dashboard

The dashboard is a Textual app whose screens (main menu, Switch, Watch,
Auto-switch view, the remove and go-live confirmations, a failed action's
output) redraw from the app's state. Its keys, feedback and rendering are
Claude Swap 1.2.0's (`tui/app.py`, `tui/dashboard.py`, `tui/widgets.py`,
`tui/modals.py`). Backend
calls block, so they run in worker threads and hand results back to the event
loop; a snapshot read is applied only if no newer read has started. One account
edit runs at a time, as Claude Swap's single-flight actions do: the keys keep
working, nothing on screen marks the running edit, and another edit, Best pick
or sign-in asked for meanwhile is refused with "Another action is still
running". A failed edit opens Claude Swap's output modal
(`modals.OutputModal`, "Switch to account 2 — failed") with the backend's own
message only for a `BackendError` (any other error shows a generic one), and
re-reads the list so the user can choose again. The menu and the account lists
are plain `ListView`s, so the cursor stops at the first and last rows. Every
list row carries its account reference, and the highlight follows `model.key`
across refreshes rather than the position, so Enter always acts on the row the
user saw. Switch leaves at once and the result arrives as a toast ("Switched
to <email>"). A disable / enable choice starts the edit and goes back to the
main menu at once; a removal starts after its confirmation and the remove
submenu stays open, its entries rebuilt from the re-read pool (the highlight
stays near its place). Both follow Claude Swap's `dashboard.py`. Watch's title
carries Claude Swap's status text: "snapshot 2m ago"
once the shown snapshot is a minute old, "refreshing 4s" while a usage pass
has run a whole tick; a 1-second timer keeps it current. A Switch or Watch
row whose shown reading changes flashes for 1.5 s (`widgets.FLASH_S`); the
first readings after the dashboard opens are its starting point and never
flash.

The mouse is on, as in Claude Swap's `app.run()`. A click on a menu entry, a
card or a button posts the same message its key does, and a click on a footer
key is that key (Textual's `simulate_key`), so every quit path, mouse or key,
goes through `quit_app` and its wait for an engine's hand-back. While that
wait runs, `on_event` drops every key but Ctrl+C and every mouse event.

`ui.orgTag` is read once at startup, as Claude Swap's app does, and
`CodexSwapApp.tag_shown` applies `accounts_meta.org_tag_shown` to the views
Claude Swap tags (cards, one-line rows, the remove submenu) and to the
Codex-only "Sign in again" rows. As in Claude Swap, the disable / enable rows,
Next best and the switch toast name the email only. The tag text is
`model.workspace_tag`, which `coswap list` and `status` also use: a label that
already ends in its id
(`Token account [id:9d9b5f]`, built in `auth/claims.py`) is tagged as
`[Token account · id:9d9b5f]` instead of nesting brackets. It is display only;
the pool's label and every `--json` field are unchanged. The plan badge comes
from the stored usage reading (the `plan_type` its response named), not from
codex-multi-auth's cached quota, which names no plan.

A card without usage says why, as Claude Swap's does: "usage unavailable ·
<note>", where the note is `switcher.ERROR_NOTES.get(kind, kind)`, the words
`coswap list` prints. `LocalBackend.usage` carries the usage store's
`lastError` as `Quota.last_error` (display only: not part of equality, never
serialized) unless a sentinel says why instead, as in `list`, and only when
`usage_store.failure_kind` recognizes it as a kind Codex Swap writes, so no
message, URL or token left in `cache/usage.json` reaches the screen. The app
reads it from the live reading, as it reads the plan, because the merge with
the cached quota keeps no display-only field.

**Auto-switch view** (`autoview.py`, a port of Claude Swap's `tui/autoview.py`).
Opening the view builds a dry-run engine (`Backend.auto_engine`: the saved
settings over the shared pool and usage store) and runs its `run_loop` in a
Textual thread worker; Claude Swap also runs the engine only while its auto
screen is up. Events reach the screen with `post_message`, which only queues,
so the engine thread never waits on the UI thread. `l` goes live through a
confirmation (`set_live(True)`, run in a worker because claiming the pins locks
the state file); `EngineBusy` from another live loop is shown and the engine
stays in dry-run. `l` again is `set_live(False)`, after which the loop hands
an engine pin back. `t` keeps a session threshold on the screen and the bar
tick and applies it once with `apply_threshold` when adjusting ends; settings
are never written. `a` is the dashboard's `auto` edit: the engine's heartbeat
then sees a user change and its stop leaves the pool alone. "Next best" ranks
the routable accounts other than the selected one by line headroom with the
engine's lines and ruler (`lines.binding_window`), from the rows' own
thresholds (`Row.threshold`, from `accounts.json`) and the shown readings.

The app keeps each engine until it has finished. Leaving the view stops the
engine at once and pops the screen; the hand-back (`stop(wait=True)`) runs in a
worker, the dashboard is usable meanwhile, and the snapshot is re-read when it
ends. Every later pool write the user asks for (an edit, Best pick, going live
again) waits for it in its own worker, so a hand-back can never undo it. Every
exit (`q`, Quit, Ctrl+C, the hand-off to sign-in) waits for it too, in a
worker, with input ignored except a second Ctrl+C, which closes the dashboard
at once; the engine thread is a thread-pool thread, which the interpreter joins
before the process ends, so the hand-back still finishes. `run_dashboard` waits
again after the app returns, for an exit that bypassed these paths. While an
engine exists the app handles SIGHUP and SIGTERM, which otherwise end the
process at once (Textual 8.2 handles only SIGTSTP and SIGCONT): the handler
runs on the main thread, stops every engine and waits up to 30 seconds for the
hand-back without needing the event loop, then asks the app to exit and
starts a five-second watchdog in case a closed terminal stalls that exit.
The 30 seconds can be shorter than the tick the engine is in: a live tick that
is refreshing an expired account cannot stop in the middle of that refresh,
and one refresh can block for over a minute (up to 35 seconds waiting for
another process's refresh lease, then a 30-second token request). A signal
during such a refresh ends the process through the watchdog before the
hand-back, leaving the engine's owner record with a dead pid, and the next
`coswap` command's dead-owner recovery hands the pin back (see "The
auto-switch engine"). `tests/test_autoview.py` checks SIGHUP, SIGTERM and a closed
pseudo-terminal against the real `coswap tui`.

**Best pick** (`b` on Switch account) is `switcher.best_pick`: the snapshot,
`Backend.switch_decisions` (the values `switch --strategy` compares) and
`switcher.select_best`, with the command's own messages. A target is pinned
through the app's ordinary `switch` edit, with its notice.

Add account exits the app with a `LoginRequest` (refused, like Claude Swap's
add actions, while another action runs). The CLI runs browser sign-in
(`Backend.sign_in`) in the plain terminal, asks `switcher.add_another` after
each sign-in that saved a login (yes signs in a new account), and relaunches
the dashboard with the last result. The themes are Claude Swap's `dark`,
`light` and `auto` (`Backend.theme` returns `ui.theme`; a saved `system`
reads as auto), and Ctrl+T cycles them in that order. For the auto theme, the
dashboard asks the terminal for its background (OSC 11, then DA1 as an ordered
end marker, with a one-second limit) before Textual starts. Like Claude Swap,
it asks whatever theme is saved, so cycling to auto later in the session
works, and caches the answer for the process. It is skipped on Windows, under tmux or GNU
screen, for `TERM=dumb` or `linux`, and without a terminal; those cases use dark.

## Launcher and router

1. `run` checks for an interactive terminal, an enabled pool entry, and a
   file-backed ChatGPT login in the Codex home, then refuses commands other
   than a new session, `resume`, and `fork`, and `-c` overrides of the router
   settings.
2. For an explicit resume ID it reads the thread's provider from Codex's SQLite
   catalog read-only. Threads under the built-in provider launch normally; a
   thread recorded by codex-multi-auth's own router provider gets that
   provider's settings; any other provider is refused.
3. The router starts on `127.0.0.1` in a background thread. Codex starts with
   `--no-daemon`, `openai_base_url` pointing at the router, the built-in
   `openai` provider, and the file credential store as per-run settings, so
   conversations stay under the provider Codex records for direct sessions.
   Ctrl-C belongs to Codex while it runs; SIGTERM and SIGHUP are forwarded.
4. The router accepts only Codex: its client key, a live pool token, or Codex's
   own unexpired login. Each request re-reads the pool, honors the pin, and
   starts from the cursor of the request's model family, as codex-multi-auth
   does. Request bodies are decoded (Codex sends zstd), WebSocket upgrades get
   426 so Codex uses HTTP streaming, and responses stream through without
   buffering.
5. Only before any response byte reaches Codex, and only in automatic mode, a
   request moves to the next eligible account after a usage-limit 429, a 401
   that does not invalidate the login, a transport error, or a failed token
   refresh. A 401 that invalidates the login ends the request instead, as in
   codex-multi-auth. Rate-limit markers, cooldowns, invalidation, and the
   cursor are written as codex-multi-auth writes them. Capacity 429s and
   server errors (also an overload reported inside a started stream) pass
   through for Codex's own retries and cost the account nothing. No usable
   account is reported as a 429; a request a revoked login ended, and a pin
   that needs sign-in or is also Codex's own login, as a 400. A pool
   account's problem is never a 401 (see [What Codex is told](#what-codex-is-told)).
6. Token refresh takes codex-multi-auth's cross-process refresh lease, so the
   two routers never spend the same single-use refresh token. The router never
   copies Codex's own login into the pool, never refreshes a saved login that
   is also Codex's own, and Codex Swap never writes `auth.json`, so that login
   stays independent of the saved accounts (see [Token refresh](#token-refresh)).

### What Codex is told

Codex answers any 401 by re-reading and refreshing its own `auth.json` login
and retrying, about six times a turn. A 401 passed through would spend the
user's own login over a pool account's problem, so an upstream 401 on any
route is the serving account's, and the router never forwards it:

- The account is marked as codex-multi-auth marks it: a token invalidation
  sets `authInvalidatedAt` with its code and the five-minute cooldown; any
  other 401 the 30-second auth cooldown.
- A 401 that invalidates the login ends the request on every route, pinned
  or automatic. This matches codex-multi-auth on no rotation, and differs
  only in the status code. Presenting another account's token right after a
  revocation is how a cascade of invalidations starts, so no other account is
  tried for that request. The answer is a 400, which Codex shows and does not
  retry, where codex-multi-auth answers 401:
  - in automatic mode, `Account N (<email>) needs sign-in — run coswap add N.
    Your next request uses another account.` (code
    `codex_account_needs_sign_in`), the last sentence only when the mark was
    saved and another account is eligible;
  - for a pin, `Account N (<email>) needs sign-in — run coswap add N`, with the
    pinned-unavailable body's fields (`reason` is the needs-sign-in marker,
    `pin_source` manual or forced).

  N is the account's slot in a read of the pool made after the mark
  (`server._signed_out`). The next request skips the account through
  `authInvalidatedAt`, as every selection does.
- A refresh the token endpoint refused for good (`RefreshError.invalidated`
  with no `reason`) ends the request the same way, in automatic mode too. A
  failed refresh that revoked nothing moves the request on: a transient
  failure, an interrupted refresh's lease, or Codex's own login.
- Any other 401 moves an automatic-mode Responses request on to the next
  eligible account, at most four per request. A route that goes to its
  account once answers the pool's 429, and so does a pool where every account
  failed.
- A pin that cannot be refreshed gets a 400 too (`server._unavailable`):
  - the needs-sign-in one when its login was marked before or refused at its
    refresh (`RefreshError.invalidated`);
  - `Account N (<email>) is also Codex's own sign-in, which Codex refreshes
    itself; sign it in again with coswap add N to give the pool its own
    login.` when its refresh token is Codex's own login
    (`policy.codex_own_login`).

  In automatic mode both move the request on to the next account, as since
  Phase 2 (codex-multi-auth also stops after its refresh endpoint revokes a
  login). A pool with no account left answers its 429, listing
  `codex-own-login` for the latter. Every other unavailable pin keeps its 429.

The router's only 401 is its own, to a caller that presents neither its key
nor a token it knows.

### Token refresh

`auth.refresh.ensure_fresh` serves the router and the live auto-switch engine.
Beyond the lease, it follows the official Codex CLI's rules for a refresh
token that no longer works (codex-rs `login/src/auth/manager.rs`):

- **Classification** (`classify_failure`). A refused refresh is permanent,
  and the login needs sign-in, on `refresh_token_expired`,
  `refresh_token_reused` or `refresh_token_invalidated` at any status (read
  from the `error` string, `error.code` or a top-level `code`), on any 401, and
  on `invalid_grant` with a 400 or a 403. A 403 without one of those codes can
  be an edge proxy's challenge, so its status alone decides nothing. A 429 or
  5xx is transient. Anything else falls back to codex-multi-auth's
  invalidation phrases. A permanent failure marks the row `authInvalidatedAt`,
  with `authInvalidationErrorCode` set to its code (one of those, else
  `token_invalidated`) and the five-minute cooldown; any other failure gets
  the 30-second auth cooldown. The log line names the slot, the status and the
  code, never the body.
- **Re-read before marking.** The failure's write re-reads the row inside the
  pool transaction and marks it only while it still holds the refused
  credential. If another holder rotated it, or a new sign-in replaced it,
  nothing is written, and the saved credential is handed back when it is
  usable (else a retryable error), as after a successful refresh.
- **One refresher per token.** Before any lease or request, the row's refresh
  token is compared by SHA-256 with the one in Codex's own `auth.json`
  (`CODEX_HOME`, else `~/.codex`; the router passes its own Codex home), which
  is read and never written. A match is refused (`RefreshError.reason`
  `codex_login`: "this login is also Codex's own sign-in; Codex refreshes it,
  so Codex Swap won't"), nothing is written, and the refusal is logged once
  per credential (per process). The router answers a pin with its own 400
  (see [What Codex is told](#what-codex-is-told)) and skips the account in
  automatic mode. The live engine quarantines the login until its credential
  changes (`codex-login`, with its own usage note).
- **Orphaned lease.** The lease is waited out as codex-multi-auth waits it, and
  never stolen. When the wait ends on a lock past its `expiresAt` whose owner
  pid is gone (`sessions.pid_alive`), the refresh fails as `lease_orphaned`
  ("a refresh was interrupted — sign in again", invalidated) and writes
  nothing: nobody will ever release that lock, so only a new sign-in, with a
  new token and lock, recovers. A live owner, an unreadable payload or a pid
  out of range is still a busy lease (`coordination_error`).

### A session's account (the forced pin)

`coswap run <account>` (or the current directory's mapping, see
`mappings.py`) is Claude Swap's session mode. The Codex equivalent is
codex-multi-auth's ephemeral per-invocation pin, `forcedAccountIndex` (issue
#623, `runtime-rotation-proxy.js`), which the launcher passes to
`start_proxy(session_account=...)`, never through the environment. For that
router only it takes precedence over the stored pin
(`policy.effective_pin`: forced, else `pinnedAccountIndex`), and every place
that reads the pin uses it: the attempt budget and the failure body in
`server.py`, the cursor move after an out-of-turn success, and `_order`,
`eligible_count`, `choose` and `move_cursor` in `policy.py`. So a session
request is a deterministic pick with no cursor advance, it rides out a
network-error cooldown as any pin does, and it fails with
`codex_pinned_account_unavailable` (pin source `forced`, upstream's "relaunch"
remedy) instead of falling back. It writes no selection: `pinnedAccountIndex`,
every cursor, `activeIndex`, `affinityGeneration` and `lastSwitchReason` stay
as they were. Rate-limit markers, cooldowns, token refresh and the
last-routed record are written as for any request.

Upstream names the forced pin by index. Codex Swap names it by account
identity (`model.identity`: the record identity and selected workspace, the
key `accounts.json`, the usage store and the auto-switch engine use) and
finds it in every fresh read of the pool (`model.index_of`), because `swap`,
`move`, `add --slot` and removals renumber slots. A token refresh stores a
legacy row's derived record id before rotating its token, so the identity
survives it; signing in again keeps a stored record id. An account that has
left the pool is still a pin with no index: the request fails with upstream's
"The pinned account is currently unavailable (missing)" sentence. One case
cannot survive: signing in again to a legacy row that never had a stored
record id changes its derived identity (the login write stores none, as
upstream's does: `tests/test_auth_oracle.py` compares the written rows and
their record ids), so a session or mapping on it then reads as gone and fails
closed. `tests/test_session_pin.py` proves the forced pin over a stored pin, on
an automatic pool, an unavailable account's body and the untouched selection
against codex-multi-auth's real router started with `forcedAccountIndex`.
Upstream answers an unavailable pin with 503; Codex Swap keeps its 429, since
Codex retries a 503 about 30 times, and answers a pin whose login needs sign-in
with the 400 in [What Codex is told](#what-codex-is-told).

The launcher resolves a named account deterministically (an ambiguous email is
an error, never a prompt), refuses a disabled one (Codex-specific: the router
would fail every request), and prints Claude Swap's notices to stderr: the
`Launching Account-N (email) [session mode]` banner, or for a run with no
account the mapping's account, else `No account mapped for <cwd>` or `Mapped
account <email> no longer exists` and a run that follows the shared pool. The
registry entry names the session account; Codex's environment gets
`CODEX_SWAP_SESSION=<launcher pid>` (see "The run-session guard" below), and a
run that follows the pool drops an inherited value.

Managed launches need Codex's own ChatGPT login to be valid: Codex refuses
overrides of its built-in provider, and its API-key mode forces an onboarding
that writes `auth.json`. Direct Codex sessions use the official CLI's own launch
and authentication path.

## The macOS menu bar

Claude Swap's menu bar is ported in two phases: P8a, the service layer (the
launchd service, the wrapper app, the `menubar` command and its flags, the
settings file, the notification identity, the framework-build warning, the
worker stamp, the `upgrade` restart and the `menubar` extra, `rumps>=0.4.0` on
macOS), and P8b, the app (`menubar.run`, below).

**The service** (`launch_agent.py`, Claude Swap's `launch_agent.py`).
`coswap menubar` does not draw the menu bar itself: it makes sure launchd runs
it (`ensure`) and returns. The LaunchAgent `com.codexswap.menubar` runs
`<console script> menubar --foreground` (the `coswap` script, kept unresolved so
it survives a reinstall of the tool's virtualenv; `python -m codex_swap` when
there is none) with `RunAtLoad`, `KeepAlive: {SuccessfulExit: false}` (a crash
restarts it; the menu's Quit, a clean exit, does not), `ProcessType:
Interactive`, logs in `~/Library/Logs/com.codexswap.menubar.log` and `.err`, and
an environment launchd would not otherwise give it: a PATH that finds `coswap`
and `codex`, the proxy and certificate variables (an empty one too, since an
empty `https_proxy` cancels `HTTPS_PROXY`), and the profile of the shell that
installed it: `CODEX_HOME`, `CODEX_MULTI_AUTH_DIR` and `XDG_DATA_HOME`, so the
worker manages the same pool and data root. `--install-service` from a shell
with other values reports each change. The plist is written 0600, since a proxy
URL can carry credentials.

- *Where the plist is* is the Start-at-login preference:
  `~/Library/LaunchAgents/com.codexswap.menubar.plist` starts at login;
  `<data root>/com.codexswap.menubar.plist` is bootstrapped for the session
  only. `set_start_at_login` moves the file and never touches launchd (the
  menu calls it from the process a bootout would kill). Both present: the login
  copy wins.
- `ensure`: no plist means first setup (register at login and bootstrap); a
  stopped job is kickstarted, an unloaded one bootstrapped, a running one left
  alone; a plist whose `ProgramArguments` no longer match is rewritten keeping
  the forwarded environment and reloaded (bootout, wait until launchd has
  dropped it, bootstrap); a running worker of an older build is restarted
  (`kickstart -k`).
- *Which build runs*: the worker writes `menubar_worker.json` (its pid, start
  time and `upgrade.install_identity()`) at start. A worker whose stamp names
  another build (version, commit, or the installed files' digest, so a rebuild
  from the checkout counts) is stale; an identity that cannot be read on either
  side never is. A worker with no stamp of its own is restarted once when it is
  older than 60 seconds (`ps -o etime`) and the data root is writable.
- launchd's own worker is recognised by pid (`launchctl print`), so `coswap
  menubar` run by launchd draws the menu bar instead of starting the service it
  already is. A `--foreground` run beside a running service refuses.
- The Login Items switch (System Settings → General → Login Items &
  Extensions) is read from launchd's disabled list and `sfltool dumpbtm`
  (about two seconds, so only before a start and for status). A switched-off
  service still starts when asked, as macOS allows, with a warning.
- `uninstall` boots the job out, clears launchd's disabled override, and
  removes both plists, the logs, the worker stamp and the wrapper app (in
  `/Applications` and the data root); a wrapper that cannot be deleted is
  reported, not fatal. `purge` runs it once a purge is confirmed, before the
  data root goes (see "The menu bar engine" below).
- `upgrade` (`upgrade._restart_menubar_if_rebuilt`, macOS) restarts a running
  service when the build identity changed; a quit one stays quit.

**The wrapper app** (`app_bundle.py`, Claude Swap's `app_bundle.py`). Menu bar
managers key status items by their owner's bundle identifier, which a bare
interpreter lacks. At every start the worker (re)builds `/Applications/codex-swap
Menubar.app` (bundle id `com.codex-swap.menubar`, kept distinct from the
launchd label): an `Info.plist` with `LSUIElement`, a `pyvenv.cfg` whose `home`
is the base interpreter's directory, `Contents/lib` with links to the install's
packages and the base `libpython`, and a byte copy of the interpreter as
`Contents/MacOS/python`. It checks that the copy can `import codex_swap`, then
re-execs into it. It stays in the plain interpreter, with a warning, when
`/Applications` is not writable (the bundle then lives in the data root), when
the bundle cannot be built or started, for a framework build of Python, and
when `CODEX_SWAP_NO_BUNDLE` is set. Outside the bundle the worker writes a small
`Info.plist` beside its interpreter so notifications have an identity.

**The app** (`menubar.py`, Claude Swap's `menubar.py` and `snapshot_source.py`)
has three layers, so that only the last needs AppKit:
- Pure display helpers on Codex's `Quota` (`usage_summary`, `format_title`,
  `format_account_label`, `health_label`, `menu_note`, `parse_switch_history`
  and the rest), compared in tests with what Claude Swap's own functions return
  for the same inputs (`tests/data/claude_swap_1.2.0_menubar_app.json`).
- `MenuBar`, the app without rumps: its state, the menu model it builds
  (`Menu` and `Item`: titles, check marks, tooltips and what each click does),
  its actions, the engine it hosts and the events it turns into notifications.
  It reaches the screen only through `MenuUI` (rebuild, the status row's title,
  the refresh interval, notify, alert, quit).
- `run()` imports rumps and AppKit lazily (a missing extra raises the CLI's
  install hint), runs `prepare_process`, sets the accessory activation policy,
  and binds a `rumps.App` to `MenuBar`: a timer on the refresh interval, a
  one-second sync tick that applies snapshots and engine events on the main
  thread, every click forwarded, and Claude Swap's purge of rumps' callback
  registry before each rebuild.

*Data.* `SnapshotSource` takes `LocalBackend.snapshot` and one
`LocalBackend.account_usage` pass, the pass `coswap list` runs, so the usage
store decides what is fetched. While the hosted engine runs, routine refreshes
read the store only, as Claude Swap's do; *Refresh now* runs a normal pass (not
the dashboard's forced one). A row shows a sentinel's note
(`switcher.SENTINEL_NOTES`, cut at its em dash, the whole note as the tooltip)
or the reading `coswap list` shows. The status row dates the selected
account's last real reading (for a sentinel row, the stored one). Snapshots
are taken on a worker thread and applied on the main thread.

*Active-change detection.* Claude Swap watches `~/.claude.json`; here the
selection lives in the pool file, so the sync tick stats it and reads it only
when its mtime changed, and refreshes when the selected account or the set of
accounts differs from the menu's (a switch from any surface, an Add from
Terminal, a removal from the CLI).

*Actions.* A click calls the command's own function with the slot it showed,
after checking that the slot still holds the account reference the menu was
built with: slots are positions, so a click after a reorder is refused ("open
the menu again") rather than redirected. Switching uses `switcher.switch_to`
and `switcher.switch` with `as_json`, so nothing prints or prompts and the
result says whether it switched; Remove (after an alert) and Disable/enable
use `remove_account` and `set_disabled`, whose terminal output, which names
emails, is discarded. Their guards apply unchanged: the run-session guard and
`remove`'s live-session refusal. *Add account…* runs `osascript` to open
Terminal on `/usr/bin/env [-u NAME] NAME=VALUE … <coswap> add`: a new Terminal
shell does not inherit the worker's environment, so `CODEX_HOME`,
`CODEX_MULTI_AUTH_DIR` and `XDG_DATA_HOME` are set again (or unset), every word
quoted for the shell and the command then quoted as an AppleScript string.
*Open full log…* runs `open -R`. Both go through `menubar.RUNNER`. The
Settings items write `menubar_settings.json`, `autoswitch.threshold` in
`settings.json` (`settings.set_setting`), or move the LaunchAgent
(`launch_agent.set_start_at_login`).

*Switch history.* `logging_config.log_switch` writes Claude Swap's line,
`Switched from account X to Y` (or `Activated account N (no prior live
account)`), by slot whenever the selection moves to another account:
`LocalBackend.change("switch")` for every manual switch and
`PoolSource.switch_to` for every engine switch. *Switch history* shows the last
ten from `codex-swap.log`. The menu bar also logs each account's usage, by
slot, when its percentages change.

**The menu bar engine.** With auto-switch on (`menubar_settings.json`,
`coswap menubar --auto-switch`, or the menu), `MenuBar` hosts the same
`AutoSwitchEngine` as `coswap auto`, live, with the saved settings.

- *Start.* It builds the engine and calls `claim()` before starting the thread
  that runs `run_loop`, as `coswap auto` does. So another live engine
  (`EngineBusy`: a `coswap auto` loop, or the dashboard's Auto-switch view gone
  live) or the run-session guard is a failed start: a notification, the status
  row's attention state with the reason as its tooltip, and the pins untouched.
  A predecessor still handing its pin back (the toggle turned off and on, a
  restart) is waited for first, on a helper thread: its ownership record names
  this very process, so a claim beside it would be refused.
- *The record.* `claim()` writes the ownership record in
  `autoswitch_state.json`: the engine's id, the menu bar's pid and a heartbeat.
  The engine's first live switch adds the account it pinned and the mode before
  it, read from the pool inside the `autoswitch` transaction, as for the loop
  (see [The auto-switch engine](#the-auto-switch-engine)).
- *Stop paths.* Each stops the engine, and `run_loop` hands an owned pin back
  in its `finally`:
  - Quit waits up to 30 seconds for the hand-back, then quits the app.
  - The toggle going off stops it; the hand-back finishes on the engine thread.
  - A new threshold restarts it (stop, then start once the old one has handed
    back), as Claude Swap restarts its engine to apply core settings. A new
    refresh interval only changes the display timer, as in Claude Swap.
  - SIGTERM (launchd stopping the job: a `bootout` for an uninstall or a
    purge), SIGHUP and SIGINT (a `--foreground` run's terminal). A
    `kickstart -k` restart (an upgrade, `--auto-switch`) kills the running
    instance; launchctl's manual does not say with which signal, so either way
    holds: a SIGTERM gets the hand-back below, and a hard kill is the killed
    process case further down, recovered by the new worker's start.
    `TerminationWatch`'s handlers only keep the default action
    away; `signal.set_wakeup_fd` wakes a watcher thread that calls
    `MenuBar.terminate`: stop, wait up to 15 seconds (under launchd's usual
    20 seconds before SIGKILL), then `os._exit(128 + signal)`. The main thread
    is never needed: under Cocoa's run loop it returns to Python only for a
    timer or a click, and not at all while an alert is open. The exit is
    unsuccessful, as dying by the signal is, so `KeepAlive: {SuccessfulExit:
    false}` restarts a menu bar a stray `kill` ended, as it would Claude Swap's.
    rumps' `App.run` calls PyObjC's `installMachInterrupt()`, which hands SIGINT
    to Cocoa; the app takes it back on rumps' `before_start` event, emitted
    right after.
  - Any other end of the app through Cocoa (`NSApp.terminate_`: a logout, or
    the menu's own Quit) emits rumps' `before_quit` from
    `applicationWillTerminate_`, where the app stops the engine and waits for
    the hand-back too (Quit has already done so).
  - The engine thread ending on its own (an exception out of `run_loop`)
    queues an `EngineStoppedEvent`; matched against the engine hosted now
    (`engine_exit_applies`), it clears it, notifies "Auto-switch stopped" and
    puts the status row into its click-to-restart state.
  - A killed process leaves its record with a dead pid: the next `coswap`
    command's dead-owner recovery hands the pin back, and so does the menu
    bar's next start, which runs through `cli.main`.
- *Writes after a stop.* Every pool write the menu makes (a switch, Remove,
  Disable/enable) first waits, bounded, for a pending hand-back, as the
  dashboard's `wait_for_handbacks` does: a hand-back still in flight would
  clear a pin of the same account the user just asked for.
- *Purge.* `coswap purge` boots the menu bar out once the purge is confirmed
  and before it deletes the data root, waits (bounded) until the booted-out
  worker no longer owns the pins, and hands back the pin of a worker that died
  first, all while the ownership record still exists. Claude Swap removes its
  menu bar after the delete. Any other live engine (a `coswap auto` loop, the
  dashboard's live Auto-switch view, a `menubar --foreground`) refuses the
  purge before its prompt (`switcher._engine_purge_cannot_stop`): purge cannot
  stop it, and deleting its record would leave it unable to hand its pin back.

Engine events reach the main thread through a locked queue drained on the
sync tick, which notifies as Claude Swap does: a live switch, a quarantined
login, all accounts exhausted, a configuration warning (Codex Swap's engine
emits none today), an error (each message, digits ignored, at most once an
hour, and logged), a failed start, and an engine that stopped.

**Safety in development.** launchd addresses the user's login session
(`gui/<uid>`) whatever `HOME` says, and the wrapper goes to the absolute
`/Applications`, so a fixture home does not isolate this layer. Every
`launchctl`, `sfltool` and `ps` goes through `launch_agent.RUNNER`, the menu's
`osascript` and `open` go through `menubar.RUNNER`, and every location (the
home, the data root, the applications folder, the interpreter) and `execv` is a
parameter: tests replace the runners with fakes (`tests/launchd_fakes.py`) and
pass temporary directories. The app runs in tests against a fake rumps
(`tests/rumps_fake.py`); the real rumps and PyObjC never load there.

## Codex Swap's own files

Codex Swap keeps its own state in its data root (`data_paths.py`, Claude
Swap's layout): `~/.codex-swap/` on macOS and Windows, and
`$XDG_DATA_HOME/codex-swap` (default `~/.local/share/codex-swap`) on Linux.
The pool drops unknown top-level keys, and codex-multi-auth strips unknown row
keys, so none of this lives in the pool.

| File | Contents |
| --- | --- |
| `settings.json` | `schemaVersion` 1 and the `autoswitch`, `ui` and `updates` settings (`settings.py`). |
| `accounts.json` | `schemaVersion` 1 and each account's `alias`, `threshold` and `priority` (`accounts_meta.py`). |
| `cache/usage.json` | The usage store. |
| `sessions/<pid>.json` | One entry per running `run` session, naming its session account. |
| `mappings.json` | `schemaVersion` 1 and the directory mappings for `run`: each normalized absolute directory with its account identity, the email (display only) and when it was added (`mappings.py`). |
| `autoswitch_state.json` | The auto-switch engine's cooldown and last switch (by account identity), its departure snapshot for the no-return bar, the unreadable-usage counters, quarantined logins (by a hash of the refresh token), and the live loop's ownership record. |
| `codex-swap.log` | The log, rotated at 1 MB with three backups: switches by slot (the menu bar's Switch history), failed usage requests, and the menu bar's usage lines. |
| `menubar_settings.json` | The menu bar's display choices and its auto-switch toggle: `show_account_name`, `title_pct`, `refresh_interval` and `auto_switch_enabled` (`menubar.MenuBarSettings`; a mistyped value reads as its default, as in Claude Swap). |
| `menubar_worker.json` | The running menu bar's `pid`, `started_at` and build identity (`launch_agent.write_worker_stamp`). |
| `com.codexswap.menubar.plist` | The menu bar's LaunchAgent while Start at login is off (see [The macOS menu bar](#the-macos-menu-bar)). |
| `cache/update_check.json` | Reserved and unused: Claude Swap caches its release lookup there, and Codex Swap has no update check (`updates.check` has no effect). |

Everything there is written atomically with 0600 files in 0700 directories.
A write through a symlinked file lands where the link points, and the link
stays. On Windows a read that meets another process's replace fails for a
moment, so every reader of these files goes through
`fsutil.read_text_with_retry`, which retries those sharing failures (and only
those, and never on POSIX) instead of reading them as a missing file.

**Settings.** Reading `settings.json` is forgiving: a missing or corrupt file
gives defaults, and an out-of-range value is clamped. A write
(`settings.set_setting`) is strict, changes only that key, and refuses to
replace a corrupt file. Keys nothing reads are kept, and `unrecognized_keys`
reports them with a "did you mean" suggestion. On the first load, while
`settings.json` does not exist, the theme from the old
`~/.config/codex-swap/preferences.json` (or under `XDG_CONFIG_HOME` or Windows
`APPDATA`) is copied into `ui.theme`: System becomes auto, Dark becomes dark
and Light becomes light. The old file is never deleted.

**Per-account metadata.** Claude Swap keeps an account's alias, switch-away
threshold and priority on its own account record. codex-multi-auth strips
unknown row keys, so Codex Swap keeps them in `accounts.json`, keyed like the
usage store by `model.key(ref)`. A swap, move or token refresh keeps them, and
removing the account through Codex Swap drops its key. Keys of accounts missing
from the current pool are never pruned, because the pool's location can change
while the data root does not. Aliases are unique among the current pool's
accounts, checked under `.accounts.lock`. Reads are forgiving (an unusable
value reads as its default). Writes validate first and refuse to replace a
corrupt or newer file. A slot number, an alias or an email selects an account
everywhere a command takes one (slot first, then alias, then email, as Claude
Swap resolves them).

**Session registry.** `run` writes `sessions/<pid>.json` (`pid`, `startedAt`,
`cwd`, and `account`: the session account's identity, or null for a run that
follows the shared pool) before Codex starts. It removes
the entry however the launch ends: a normal exit, Codex ending on a forwarded
signal, a failed start or an exception. `sessions.live_sessions()` returns the
entries whose process still exists, using `os.kill(pid, 0)` on POSIX and
psutil on Windows, and deletes the rest, such as those left by a killed
process. `sessions.live_pids_for(identity)` is the one comparison the
auto-switch engine's skip (`PoolSource.live_session_pids_for`: a live tick
never freshens or pins a session's account, and leaves its expired token
alone) and `remove`'s refusal share. A run that follows the pool names no
account, so it holds nothing back. A registry write that fails is logged and
Codex still starts: the router still keeps the session on its account, but
the refusals below cannot see it.

**Directory mappings.** `mappings.py` ports Claude Swap's `mappings.py`:
`normalize_path` (expanded, absolute, symlinks resolved, `normcase`d) and the
nearest-ancestor lookup (the longest mapped key on the chain from the root to
the directory). An entry names the account identity, never a slot, with its
email for display. Reads are forgiving; a write is a read-modify-write under
`.mappings.lock` that refuses to replace a corrupt or other-version file, as
`accounts.json` does. Removing an account through Codex Swap (`remove`, or the
occupant `add --slot` overwrites) drops its mappings and says how many;
`purge` takes the file with the data root. Windows paths (drive letters, case
folding) are unverified.

**The run-session guard.** Claude Swap's `_refuse_session_shell` refuses
account changes from a shell inside a `cswap run` session. Here the launcher
sets `CODEX_SWAP_SESSION=<launcher pid>` for a run with a session account, and
`sessions.refuse_session_shell()` refuses only while `sessions/<that
pid>.json` is live and names an account, so a stale exported value never
refuses. Its call sites follow Claude Swap's nine:

| Claude Swap (`switcher.py`) | Codex Swap verb | Where it is checked |
| --- | --- | --- |
| `set_alias` (1114), `unset_alias` (1150) | `alias N NAME`, `alias N --unset` | `switcher.set_alias`, `LocalBackend.set_alias` |
| `swap_accounts` (1211) | `swap` | `switcher.swap_accounts`, `LocalBackend.swap` |
| `move_account` (1646) | `move` | `switcher.move_account`, `LocalBackend.move` |
| `add_account` (4184) | `add`, `add N`, the dashboard's Add and Sign in again | `switcher.add_account`, `LocalBackend.sign_in` (before the browser), `LocalBackend.replace` |
| `add_account_from_token` (4468) | none (no token accounts) | |
| `remove_account` (4672) | `remove`, the dashboard's Remove | `switcher.remove_account` (before the prompt), `LocalBackend.change`/`remove` |
| `_perform_switch` (7690) | `switch N`, bare `switch`, `switch --strategy`, the dashboard's switch and Best pick; Codex-only `auto on` and the Auto-switch view's `a` | `switcher.switch`/`switch_to`, `LocalBackend.change` |
| `_perform_switch` via the engine's `switch_to` | a live `coswap auto` loop or `--once`, the Auto-switch view's go-live | `cli._run_auto_engine` (at start), `AutoSwitchEngine.claim` |
| `purge` (8369) | `purge` | `switcher.purge` |

As in Claude Swap, `threshold`, `priority`, `enable`/`disable`, `map`/`unmap`,
`config` and every read stay allowed, and so does a dry run, which writes
nothing. The dashboard's edits reach the backend's check and show its message
in the output modal; going live shows it as a warning and stays in dry-run.
Dead-owner recovery (`recover_engine_pin`) still runs at the start of every
command inside a session, before any refusal. The guard is best effort: a
user who sets Codex's `shell_environment_policy` to drop
`CODEX_SWAP_SESSION` bypasses it.

**Log.** `codex-swap.log` is created on the first record written; a command
that logs nothing leaves no file. It records INFO and above, such as failed
usage requests by slot and error kind. `--debug` adds DEBUG records and
copies them to stderr. Records never contain a token, request headers, a
response body or an email.

## Data boundaries

The CLI and dashboard write their own files only in the data root, except
the file `coswap export` is told to write and, on macOS, the menu bar's
LaunchAgent in `~/Library/LaunchAgents`, its logs in `~/Library/Logs`, its
wrapper app in `/Applications` and the notification `Info.plist` beside the
interpreter (see [The macOS menu bar](#the-macos-menu-bar)); `coswap menubar
--uninstall-service` and `purge` remove all but the last. Account edits, sign-in, refresh,
router write-backs and `coswap import` go through the pool transaction. The CLI and Codex own the conversation files.
`coswap upgrade` writes nothing itself: it runs uv or pipx, which rewrite the
installed tool, reads the installed metadata before and after, and on macOS
restarts a running menu bar when the build changed.

Use synthetic credentials and conversations for fixtures. Treat the native
login, the pool and its backups, real account or workspace data, and user
transcripts as private local state. The test suite refuses writes to the real
Codex home and to the real data root (every platform's layout), and runs
every oracle process in a temporary home. It also refuses to start
`launchctl`, `sfltool`, `osascript`, `open`, `defaults` or `killall`, any exec,
and writes to the real `~/Library/LaunchAgents`, `/Applications`,
`~/Applications`, the menu bar's logs and an `Info.plist` beside the test
interpreter, and makes an import of the real rumps or PyObjC fail as if the
extra were not installed.
