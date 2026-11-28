# Architecture

## Components

| Module | Responsibility |
| --- | --- |
| [`src/cli.tsx`](../src/cli.tsx) | Command parsing, script output, dashboard entry, and terminal handoff for sign-in. |
| [`src/dashboard.tsx`](../src/dashboard.tsx) | Ink views, keyboard navigation, account confirmation, theme previews, and lifecycle of quota polling. |
| [`src/model.ts`](../src/model.ts) | Workspace labels, exact account references, selection rules, and pure pool mutations. |
| [`src/backend.ts`](../src/backend.ts) | Primary pool reads, backend transactions, OAuth delegation, quota observations, preferences, and managed process launch. |
| [`src/launcher-hook.ts`](../src/launcher-hook.ts) | Version-checked compatibility adapter for the managed launcher, its helper, and the sign-in flow. |

The dashboard and CLI use the same backend interface. UI tests substitute a
fixture backend. Integration tests use a temporary Codex home and the real
storage layer or a loopback router with synthetic upstream responses.

## Account state and control flow

The saved pool is owned by codex-multi-auth. Codex Swap reads the primary
global pool resolved by that backend, normally
`~/.codex/multi-auth/openai-codex-accounts.json` or the configured
`CODEX_MULTI_AUTH_DIR`. The app maintains no separate credential database.

A displayed row carries a reference derived from a stable record identity
and its current workspace. For older records, the reference uses identifying
metadata. An edit reloads and matches the reference inside a backend storage
transaction before persisting. A pin follows its account when another row
is removed. Disabling or removing the pinned entry clears the pin. Edits
advance the backend's affinity generation so running routers can apply the
new selection.

The browser flow hands control to the pinned backend in an interactive
terminal, then returns to the dashboard and reloads the pool. The app uses
the backend's preserve-selection flow and suppresses native CLI selection
sync. Because that flow bypasses the backend's own menu, the adapter makes
a cancelled sign-in prompt exit back to the dashboard. The dashboard pauses
its terminal input while the backend owns the terminal. Display and script
output contain only account labels, health, selection, and quota
projections.

The backend runs a one-time install setup before its commands on a global
install. That setup can rewrite the Codex config, bind the desktop app, and
install launchers. Codex Swap's status and sign-in calls use the backend's
`--ignore-scripts` opt-out, which skips that setup without recording it as
done. The managed launcher carries the opt-out for the manager processes it
starts, and the adapter removes it wherever the launcher starts Codex, so npm
commands in a managed session still run lifecycle scripts.

## Usage data

The dashboard and CLI read cached status through the backend. Cached data
is mapped back to the current rows only when the account list still matches.
**Selected** uses pool state. **Last routed** uses observed runtime state
or the most recent recorded inference activity.

Watch adds periodic usage GET requests using the workspace's saved access
token. It reads at most three accounts concurrently, uses bounded request
timeouts, and checks the response's user and workspace identity before
accepting quota data. A disabled, invalidated, or expired credential
produces an unavailable reading. The watcher stops polling on exit and
retains usable prior readings with a stale indicator when a refresh fails.

Readings are placed by the window length the workspace reports: up to six
hours is the five-hour window and six days or more is the weekly window.
A reading without a length keeps its reported position. A reading of any
other length is omitted rather than shown under the wrong label.

## Launcher and data boundaries

1. `codex-swap run` checks for an interactive terminal, enabled pool
   entries, and a file-backed native ChatGPT login in the configured
   Codex home.
2. A child Node process loads the adapter and runs the pinned backend's
   launcher. The adapter checks the upstream version and expected source
   markers. It refuses incompatible bindings or an unavailable router.
3. Managed launches use the loopback router with `--no-daemon` and the
   canonical Codex home. The process-scoped adapter keeps native provider
   metadata available to Codex and consults the SQLite thread catalog
   read-only for explicit resume IDs, including compressed rollouts. It also
   suppresses the router's upgrade notice, since Codex Swap pins the router.
   Each launch passes the file credential store as a per-run setting, so
   Codex reads the checked login without a change to its config file.
4. Codex inherits the loader through `NODE_OPTIONS`, so every Node process
   it starts loads the adapter. Outside the router and sign-in modules the
   adapter's load hook passes modules through unchanged. It reads the hook
   API at runtime, so Node versions without it load the adapter as a no-op.
5. The backend handles credential refresh and request routing. Direct
   Codex sessions use the official CLI's own launch and authentication path.

The dashboard writes only the theme preference to its own config directory.
It respects `XDG_CONFIG_HOME`, Windows `APPDATA`, or the default
`~/.config/codex-swap/preferences.json`. Managed account edits write through
the backend's transaction layer. The CLI and router own the conversation
files. The compatibility adapter is applied in memory and changes no
installed dependency file.

Use synthetic credentials and conversations for fixtures. Treat the native
login, backend pool and backups, real account or workspace data, and user
transcripts as private local state.
