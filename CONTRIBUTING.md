# Contributing

Start with the [product specification](docs/PRODUCT.md) to understand the
menu and routing behavior. The [architecture notes](docs/ARCHITECTURE.md)
show where each responsibility lives. Keep user-facing commands consistent
with the [user guide](docs/USAGE.md).

## Development

Use Python 3.12 or later and [uv](https://docs.astral.sh/uv/). The
compatibility tests also need Node.js 22, which runs only the pinned
codex-multi-auth oracle in `compat/`:

```sh
uv sync
npm ci --ignore-scripts --prefix compat
uv run coswap --help
uv run coswap
```

The last command opens the dashboard with the account pool for your current
environment. For development with account edits, point `CODEX_HOME` and
`CODEX_MULTI_AUTH_DIR` at temporary directories with fixture entries, and
`HOME` (or `XDG_DATA_HOME` on Linux) too, so Codex Swap's own settings, usage
cache and log stay out of your real data root. The test
fixtures show how to set this up. Use synthetic account labels, tokens, and
conversations in committed files and bug reports.

## Verify a change

```sh
uv run pytest -q
uv run python scripts/verify_python_package.py
```

| Area | Verification |
| --- | --- |
| Shared pool | `tests/test_paths.py`, `test_record_id.py`, `test_schema.py`, `test_lock.py` and `test_store.py` check path resolution, normalization, serialization, the cross-process lock, and transactions against the codex-multi-auth oracle, including concurrent Python and Node writers. |
| Account identity and edits | `tests/test_model.py` and `test_cli.py` exercise duplicate-email workspaces, target resolution by slot, alias and email, stale references, pinning, enabling, disabling, removal, and the swap and move reorders. `test_cli.py` covers every command's arguments, messages, prompts with and without a terminal, `--yes`, JSON shapes, `--debug`, the root guard, the error envelope and the exit statuses; `add` runs the real login write with the OAuth step stubbed. `test_accounts_meta.py` covers the alias, threshold and priority rules and `accounts.json`'s forgiving reads and strict writes, `test_printer.py` the command line's colors, and `test_model.py` the workspace tag for every label `auth/claims.py` builds. |
| Pool reorders | `tests/test_reorder.py` runs codex-multi-auth's real router on the fixture pool, in its provider and native modes, with a request held at a fake upstream across a swap, move, insert, removal or `add --slot` overwrite. It checks the router's save log for the stale save, and shows the pin and cursors keep their accounts without a generation bump and move with one. `test_proxy.py` covers the same reorders against Codex Swap's router, between requests and during one. |
| Auto-switch engine | `tests/test_autoswitch.py` ports Claude Swap's engine scenarios (thresholds and per-account lines, the weekly line, hysteresis, cooldown, the no-return bar, all exhausted, failover, every strategy, dry-run, quarantine, two engines contending) with a fake clock and readings seeded into the usage store, plus Codex's routability rules. `test_autoswitch_refresh.py` runs the real refresh and lease against a fake token endpoint: a live tick refreshes an expired candidate before reading it, and a dry run, a `--once` run under a live loop and the expired active account refresh nothing; a revoked login is quarantined, and a held lease or a failure backs off without starving the other candidates' polls; `list`, `status` and the dashboard never refresh. `test_autoswitch_owner.py` covers the pin a live loop owns on every exit path (stop, an exception, an interrupt, going back to dry-run), crashes before and after the pool write, a reused pid, inheriting a dead owner, user changes, `--once` and two loops. `test_autoswitch_cli.py` runs `coswap auto`, the crash check at every command's start, and the loop in a child process stopped by Ctrl-C, SIGTERM, SIGHUP and SIGKILL. `test_autoswitch_gate.py` proves the `autoswitch` and `restore-auto` pool ops against codex-multi-auth's real router through the staged stale save. |
| Terminal interactions | `tests/test_tui.py`, `test_widgets.py`, `test_appearance.py` and `test_format.py` exercise the screens, Claude Swap 1.2.0's keys (`q` everywhere on the dashboard, Escape and ← without a hint, Switch's Escape, `q` and `s`), the remove confirmation with Remove focused, cancellation, the dark/light/auto themes and the background probe, usage bars and cards with their alias, `th N%`, plan and pace badges, the `ui.orgTag` rule and the unnested workspace tag in the views Claude Swap tags (and none on the disable / enable rows, Next best and the switch toast), the fit at 80×24 and 120×40, lists that stop at their first and last rows, the disable / enable choice that goes back at once and the remove submenu that stays open, Watch, Best pick, the switch and busy toasts with no saving note, the output modal, the card's "usage unavailable · …" note on the real backend with only known failure kinds reaching it (`test_usage_store.py` checks every kind the code writes passes `failure_kind`), the status text with a fake clock, the 1.5-second row flash, and the three-second tick. `test_tui_mouse.py` clicks the way the terminal driver does (through `App.on_event`): the footer's `q` and the Quit row wait for a live engine's hand-back, and clicks are dropped while they wait. `test_autoview.py` runs the Auto-switch view on the real backend and engine: dry-run on opening, the go-live confirmation, another live loop, the session threshold, `a`, store-only polling, every way of leaving a live view (including a quit or a switch while the hand-back is in flight), Best pick on the pool, every event's log line in both themes, and SIGHUP, SIGTERM and a closed terminal against `coswap tui` in a pseudo-terminal. |
| Usage and runtime state | `tests/test_usage.py` and `test_runtime_state.py` cover usage requests and their failure kinds against a local fake, and cached state against the oracle's `status --json`. `test_usage_store.py`, `test_poll_policy.py` and `test_pace.py` cover the shared usage cache (serving, backoff, 429 holds, trust, claims), its cadence, and weekly pace. |
| Codex Swap's own files | `tests/test_data_paths.py`, `test_settings.py`, `test_accounts_meta.py`, `test_mappings.py` and `test_sessions.py` cover the data root on each platform, settings validation, clamping, unknown keys and the theme migration, `mappings.json` (normalized keys, the nearest mapped ancestor, pruning by account, forgiving reads and strict private writes; POSIX paths only), and the session registry with both platforms' liveness checks, its session account and the run-session guard's liveness rule. |
| Sign-in and refresh | `tests/test_auth_*.py` and `test_refresh*.py` use fake OAuth endpoints and the oracle for pool writes, the refresh lease, and pending credentials. |
| Launcher and router | `tests/test_launcher.py`, `test_proxy*.py` and `test_e2e.py` cover the argument guard, resume lookup, signals, the session entry on every exit path, routing, failure policy, and streaming against fake upstreams. `test_launcher.py` also covers `run <account>`: resolution by slot, alias and email (an ambiguous email is an error), the nearest mapped directory, a mapping whose account left, the disabled-account refusal, the registry's account, `CODEX_SWAP_SESSION` (set for a session account, dropped otherwise), the stderr notices, and the auto-switch engine skipping a running session's account in a live tick. `test_proxy.py` and `test_proxy_policy.py` cover a session's forced pin at every place the router reads the pin: over a stored pin, on an automatic pool, through a network-error cooldown, failing closed (gone, disabled, needing sign-in, rate-limited), no selection write, and following its account across a swap, move, another account's removal, a token refresh and signing in again. `test_session_pin.py` proves the forced pin against codex-multi-auth's real router started with `forcedAccountIndex`. `test_e2e.py` sends a stub Codex's request through the real router for a session account. |
| `run` sessions on the command line | `tests/test_run_session.py` covers `run`'s grammar and help, `map` and `unmap` with their outputs, the run-session guard at each of Claude Swap's call sites (and the setters it leaves unguarded), its liveness rule, dead-owner recovery inside a session, `remove`'s and `add --slot`'s live-session refusal with mapping pruning, `purge`, and `list`'s running sessions with their accounts. `test_tui.py` and `test_autoview.py` show the refusals in the dashboard on the real backend. |
| Moving accounts | `tests/test_transfer.py` covers `export`, `import` and `import-usage` on fixture homes with opaque tokens: the envelope and exactly which row fields each mode keeps, `--account`, a skipped login, the planted symlink, every input check and message (stdin and files, encrypted or not), every flag guard, the root guard and dead-owner recovery, matching by login identity (two workspaces of one email), an alias another process takes mid-import, skip, `--force` (slot, identity, legacy record id, routing state, alias, threshold, priority, the enabled flag under a pin, the mirror), a `--full` file importing its login only, a refused second row with a saved identity, the auto-heal on a needs-sign-in mark and on a quarantine of the current token (and not of an older one, decided inside the transaction), the strike notes, the run-session warning and the selected-account note, a refresh in flight holding the lease, the round trip into an empty home and one holding some of the accounts, `import-usage` matching on server-side ids (never a reading of another workspace of the same login), its validation, the "newer reading wins" rule, the hold against every collector and over an expired token, and that no token reaches stderr, the log or Codex Swap's files. `test_transfer_oracle.py` checks the pool after an import against codex-multi-auth's loader and router, including an import while its router is already running (the reorder gate's held request and stale save, pinned and automatic) and a fresh home's seeded cursors; `test_transfer.py` also covers that seed (fresh, not fresh, unusable `activeAccountNumber` values, never a pin). |
| Upgrading | `tests/test_upgrade.py` runs `upgrade` and `update` against fake `uv` and `pipx` scripts on a temporary PATH and a fixture install (prefix, uv receipt and dist-info): the install method and its overrides, every receipt source and a missing or corrupt receipt, the command for each, a checkout that is gone, the package manager's failing status, `uv` missing from PATH, an unknown method, Windows, Ctrl-C, each before/after message read from disk by a real fresh interpreter, the help line and alias, and the guards (`--json` and every modifier refused, no root or run-session refusal, dead-owner recovery first, nothing written). |
| macOS menu bar (service layer) | `tests/test_launch_agent.py` runs the LaunchAgent against a fake launchd (`tests/launchd_fakes.py`) on temporary directories: the plist, its PATH, the forwarded environment (empty values included), the path helpers, `ps`'s elapsed time and the Login Items parse against goldens from Claude Swap 1.2.0's own functions (`tests/data`, made by `tests/data/make_claude_swap_menubar_goldens.py`); `resolve_program` for uv, pipx, `codex-swap`, the bundle and the interpreter fallback; the worker stamp and staleness (version, commit, checkout rebuild, unknown builds, a worker without its stamp); every `launchctl` sequence of `ensure`, `install`, `uninstall`, `kickstart`, `status` and Start at login, with failures, a slow bootout and a slow spawn; and that no Claude Swap name reaches a plist, launchd or the disk. `test_app_bundle.py` builds the wrapper app into a temporary applications folder from a fixture interpreter (and, on a non-framework macOS Python, from the running one, which must import `codex_swap`), and covers `in_bundle`, `reexec_reason`, `maybe_reexec` with a recording `execv`, the opt-out and `interpreter_error`. `test_menubar.py` covers `MenuBarSettings`, the notification identity and the framework warning against Claude Swap's goldens, `prepare_process` and `run`'s P8a refusal. `test_menubar_cli.py` covers `menubar`'s help, every flag and guard, the macOS-only and root refusals, the P8a refusal before any launchd call, launchd's worker by pid, the start, install, uninstall and status output, the auto-switch toggle and its rollback, the missing extra, and `purge`'s removal of the menu bar; `test_upgrade.py` the restart after an upgrade. |
| Installable package | `scripts/verify_python_package.py` builds the wheel and sdist, checks both against allowlists, installs into a private environment, and runs both commands. |

The oracle tests skip when Node or `compat/node_modules` is missing; CI always
runs them. A test hook refuses writes to the real Codex home and to the real
Codex Swap data root, a test that would send a usage request or a token
refresh anywhere but a loopback fake fails, a `uv` or `pipx` that is not a fake under the temporary
directory is refused (the installed tool is protected like the account storage), and every oracle
process runs in a temporary home with codex-multi-auth's side effects switched off. The menu bar's
service layer is not isolated by a temporary HOME (launchctl addresses the real login session, and
the wrapper app goes to `/Applications`), so the hook also refuses to start `launchctl`, `sfltool`,
`osascript`, `open`, `defaults` and `killall`, refuses any exec, and protects the real
`~/Library/LaunchAgents`, `/Applications`, `~/Applications`, the menu bar's logs and an `Info.plist`
beside the test interpreter; every test runs with a fake launchd that refuses any change and a
temporary applications folder, and anything the hook refuses fails the test even when the code
swallows the error. `tests/test_safety.py` proves each rule. Never run `coswap menubar` itself
while developing.

CI runs the tests and the package check on macOS, Linux, and Windows with
Python 3.12 and 3.14. For terminal handoff, routing, or compatibility changes,
also follow the [manual release checks](docs/RELEASING.md#manual-platform-checks).
When changing the supported Codex or codex-multi-auth version, update the
oracle in `compat/`, recheck the routing contract, and preserve shared
history, account identity, and native login behavior.

Keep fixes focused. Update the relevant docs when commands, menu behavior,
storage assumptions, or release requirements change. Include test evidence
and any platform checks still pending in review.
