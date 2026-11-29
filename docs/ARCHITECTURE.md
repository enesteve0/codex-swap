# Architecture

Codex Swap is a Python package (`src/codex_swap`). It has no runtime dependency
on codex-multi-auth: it reads and writes that tool's account pool and runtime
files in their exact format, so both can run at the same time.

## Components

| Module | Responsibility |
| --- | --- |
| [`cli.py`](../src/codex_swap/cli.py) | Command parsing, script output, dashboard entry, and the terminal handoff for sign-in. |
| [`tui/`](../src/codex_swap/tui) | The Textual dashboard, styled after Claude Swap's terminal UI: `app.py` holds the screens, navigation, worker threads and polling; `widgets.py` the palette, usage bars, account cards and rows; `appearance.py` the terminal background probe for the System theme; `codex_swap.tcss` the layout. |
| [`model.py`](../src/codex_swap/model.py) | Workspace labels, exact account references, selection rules, and pure pool edits. |
| [`backend.py`](../src/codex_swap/backend.py), [`local.py`](../src/codex_swap/local.py) | The interface the dashboard and CLI share, and its real implementation. |
| [`pool/`](../src/codex_swap/pool) | The shared pool: path resolution, normalization, serialization, the cross-process lock, and transactions. |
| [`runtime_state.py`](../src/codex_swap/runtime_state.py) | Read-only cached quota and routing state from codex-multi-auth's runtime files. |
| [`usage.py`](../src/codex_swap/usage.py) | Read-only live usage requests for the dashboard. |
| [`auth/`](../src/codex_swap/auth) | Browser sign-in, token claims, and lease-safe token refresh. |
| [`launcher.py`](../src/codex_swap/launcher.py) | `run`: preconditions, the argument guard, resume provider lookup, and the Codex child process. |
| [`proxy/`](../src/codex_swap/proxy) | The loopback router that sends each Codex request through an eligible saved account. |
| [`prefs.py`](../src/codex_swap/prefs.py) | The theme preference, Codex Swap's only own file. |

The dashboard and CLI use the same backend interface, so dashboard tests
substitute a fixture backend. Pool, runtime, sign-in, refresh, and router tests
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
the pin. Edits advance the affinity generation so running routers apply the new
selection.

Sign-in runs in the plain terminal after the dashboard exits, then the
dashboard comes back with the result as a notification. A new entry gets the record identity the
router would derive; selection, pin, and generation are left unchanged. Display
and script output contain only account labels, health, selection, and quota
projections.

## Usage data

**Selected** uses the pin, then the Codex cursor, then the active index.
Cached quota and **Last routed** come from codex-multi-auth's runtime files:
the quota cache, reset-credit readings, the runtime and app status files, and
inference activity, read without locking or writing. **Last routed** falls back
to the account with the most recent recorded inference.

While the main menu, Switch account or Watch accounts is shown, the dashboard
adds periodic usage GET requests using each workspace's saved access token:
one cycle on opening and then every 60 seconds, never two cycles at once. A
cycle reads at most three accounts concurrently, uses bounded request
timeouts, and checks the response's user and workspace identity before
accepting quota data. A disabled, invalidated, or expired credential produces
an unavailable reading without a request. Auto-switch view re-reads only the
snapshot, every five seconds. Polling stops when the dashboard quits and before
it hands over to sign-in. Cards show the newer of the live reading and the
cached quota (codex-multi-auth refreshes that cache while it routes; Codex
Swap's own router never writes it), and retain usable prior readings, dimmed
as stale, when a refresh fails.

Readings are placed by the window length the workspace reports: up to six
hours is the five-hour window and six days or more is the weekly window.
A reading without a length keeps its reported position. A reading of any
other length is omitted rather than shown under the wrong label.

## Dashboard

The dashboard is a Textual app whose screens (main menu, Switch, Watch,
Auto-switch view, the remove confirmation) redraw from the app's state. Backend
calls block, so they run in worker threads and hand results back to the event
loop; a snapshot read is applied only if no newer read has started. One account
edit runs at a time, and keys other than Ctrl+C and Ctrl+T are ignored until it
finishes. A failed edit shows the backend's own message only for a
`BackendError` (any other error shows a generic one) and re-reads the list so
the user can choose again. Every list row carries its account reference, and
the highlight follows `model.key` across refreshes rather than the position,
so Enter always acts on the row the user saw.

Add account exits the app with a `LoginRequest`; the CLI runs browser sign-in in
the plain terminal and relaunches the dashboard. For the System theme, the
dashboard asks the terminal for its background (OSC 11, then DA1 as an ordered
end marker, with a one-second limit) before Textual starts. Like Claude Swap,
it asks whatever theme is saved, so choosing System later in the session
works, and caches the answer for the process. It is skipped on Windows, under tmux or GNU
screen, for `TERM=dumb` or `linux`, and without a terminal; those cases use Dark.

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
   without a token-invalidation message, a transport error, or a failed token
   refresh. Rate-limit markers, cooldowns, invalidation, and the cursor are
   written as codex-multi-auth writes them. Capacity 429s and server errors pass
   through for Codex's own retries. No usable account is reported as a 429.
6. Token refresh takes codex-multi-auth's cross-process refresh lease, so the
   two routers never spend the same single-use refresh token. The router never
   copies Codex's own login into the pool, and Codex Swap never writes
   `auth.json`, so that login stays independent of the saved accounts.

Managed launches need Codex's own ChatGPT login to be valid: Codex refuses
overrides of its built-in provider, and its API-key mode forces an onboarding
that writes `auth.json`. Direct Codex sessions use the official CLI's own launch
and authentication path.

## Data boundaries

The dashboard writes only the theme preference to its own config directory.
It respects `XDG_CONFIG_HOME`, Windows `APPDATA`, or the default
`~/.config/codex-swap/preferences.json`. Account edits, sign-in, refresh, and
router write-backs go through the pool transaction. The CLI and Codex own the
conversation files.

Use synthetic credentials and conversations for fixtures. Treat the native
login, the pool and its backups, real account or workspace data, and user
transcripts as private local state. The test suite refuses writes to the real
Codex home and runs every oracle process in a temporary home.
