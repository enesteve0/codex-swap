# User guide

Every command works as `codex-swap` or the short alias `coswap`. The examples
use `coswap`.

## Set up accounts

Start with the [installation steps](../README.md#quick-start). Codex Swap uses
your existing codex-multi-auth account pool for saved ChatGPT sign-ins, and it
can share that pool with a codex-multi-auth router that is running at the same
time.

On an empty setup, run `coswap add` or choose **Add account** in the
dashboard. Choose how to sign in: open the browser, or paste the redirect URL
yourself (useful for a private window or another device). Finish sign-in and
select the workspace you want. To refresh an existing saved login, choose
**Sign in again** with its account and workspace, or run `coswap add <slot>`.
To cancel, choose **Back**; the dashboard returns without a change.

Managed sessions (`coswap run`) also need the official Codex CLI's own ChatGPT
login, which is separate from your saved accounts. Codex keeps conversations
under its built-in provider only while that login is valid. The supported
configuration is `cli_auth_credentials_store = "file"` in the Codex home,
followed by `codex login` using that configuration; `codex login status`
verifies it. Signing Codex in again replaces only that one login and leaves
your saved accounts unchanged. Codex Swap never copies Codex's login into the
pool, so the two never share a refresh token. Treat files containing saved
logins as credentials.

## Switch, watch, and resume

```text
coswap list                       Show saved accounts and cached quota
coswap status                     Show mode, selection, and last routing
coswap switch 2                   Pin the workspace currently in slot 2
coswap auto on                    Return to automatic selection
coswap watch                      Open the usage watcher
coswap run                        Start a managed Codex conversation
coswap run -- resume --all        Open the shared conversation picker
coswap run -- resume <thread-id>  Reopen a specific thread
```

Open managed Codex in the project where you want to work. Use the dashboard
or another terminal to change the managed account. The switch takes effect
on subsequent requests. For work confined to a particular workspace, check
the pin before sending a prompt. Pinning applies to the shared pool, so
changes can affect other managed terminal sessions and a codex-multi-auth
router that shares the pool.

In automatic mode, a request that an account rejects for its usage limit
moves to the next eligible account before any reply reaches Codex. Once a
reply has started, an interruption is shown as a failure and never replayed
on another account. In pinned mode the selected account is the only one used.

The dashboard opens with cached readings. While the main menu, Switch
account or Watch accounts is open, it refreshes usage with read-only requests
every minute; Auto-switch view re-reads the selection every five seconds.
The main menu shows the selected account as a card and the others as one-line
rows (`5h 92% · 7d 63%`, `?` for a window without a reading). Watch shows
every account as a card with a bar per window, for example
`5h ━━━━━━━━━━━━━━━━━━━━━━╸───────  76%  resets 2h 47m · 20:39`: whole-percent
usage, the time until the reported reset and, when the row has room, the
local clock time of the reset. Bars turn amber from 70% and red from 90%.

- **usage unknown** on a bar: that window was not reported, or its reset has
  passed, even if the other window has data.
- **usage unavailable**: no usable reading for the account.
- A dimmed bar is stale: older than five minutes or kept after a failed
  refresh. The card header shows the reading's age, such as `· 12m ago`.
- An account that needs sign-in, has a disabled workspace or is cooling down
  shows that instead of bars, followed by its last reading.

`coswap list` prints the same states as **Not reported**,
**Quota unavailable** and **(stale)**. A reset time should be interpreted as
reported by the workspace. Use a slot from the most recent `list` output if an
email corresponds to two workspaces.

### Dashboard keys

| Key | Where | Action |
| --- | --- | --- |
| ↑ ↓, Enter | Menus and lists | Move and choose. |
| Escape, ← | Submenus | Go back one level. |
| `q` | Main menu | Quit. Quitting stops the dashboard's polling. |
| `q`, Escape | Other screens and submenus | Go back. |
| `s`, `w`, `g` | Main menu | Open Switch account, Watch accounts or Auto-switch view. |
| `f` | Main menu, Watch | Refresh usage now. |
| `s` | Watch | Show a cursor on the selected account. Enter pins the highlighted account and stays on Watch; Escape hides the cursor again. |
| `y`, `n` | Remove confirmation | Remove, or cancel. Cancel has focus first. |
| Ctrl+T | Any screen | Cycle the theme: System, Dark, Light. Each step is saved. |
| Ctrl+C | Any screen | Quit. |

Results such as `Pinned #2 …` and errors appear as short notifications. A
highlighted account stays highlighted when a refresh reorders the list.

## Command reference

| Command | Behavior |
| --- | --- |
| `coswap` | Open the main menu. |
| `list [--json]` | List accounts and cached quota. JSON includes the same selected account and runtime information as `status --json`. |
| `status [--json]` | Show selection, mode, and last routed account. |
| `switch [slot\|email]` | Open the picker or pin a saved entry directly. |
| `watch` | Open Watch accounts over the main menu; Escape returns to the menu. |
| `auto [status\|on]` | Open Auto-switch view, print the current status, or clear the pin. |
| `add [slot\|email]` | Add an account, or sign in again to a specific saved entry. Requires a terminal. |
| `enable <slot\|email>` | Return a saved entry to the routing pool. |
| `disable <slot\|email>` | Exclude the saved entry from routing. Releases its pin if selected. |
| `remove <slot\|email> --yes` | Remove the saved entry locally. The dashboard provides an interactive confirmation instead. |
| `theme [system\|dark\|light]` | Open the Theme menu or save a theme from the CLI. System follows the terminal's light or dark background. |
| `run [-- <codex arguments>]` | Launch a local interactive Codex session, resume, or fork through the managed router. Exits with Codex's exit code. |
| `help`, `--version` | Show CLI help or print the installed version. |

All commands in the first column start with `coswap` or `codex-swap`. Use
`list --json` or `status --json` for scripts and an interactive terminal
for the menus, sign-in, and managed Codex.

`run` accepts only a new session, `resume`, or `fork`; other Codex commands
belong to the official `codex` command. It also refuses `-c` options that would
replace `openai_base_url`, `model_provider`, `model_providers.*`, or
`cli_auth_credentials_store`, because those settings send Codex through the
router. To use a specific Codex binary, set `CODEX_SWAP_REAL_CODEX_BIN` to its
full path; otherwise `codex` is found on `PATH`.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The dashboard is empty | Confirm the configured Codex home and account pool. Use Add account for a new setup. |
| `run` says it needs a file-backed ChatGPT login | Make sure the official CLI completed ChatGPT sign-in using file credential storage in the same Codex home. |
| Codex shows its "Sign in with ChatGPT" screen under `run` | Codex's own login has expired and could not be renewed. Sign in on that screen, or run `codex login`; your saved accounts are not affected. |
| A saved account shows Needs sign-in | Sign in again from Add account, using the existing entry and its selected workspace. |
| A switch says the workspace changed | Reopen the picker or rerun `list` and select the current entry. |
| Auto-switch view stays pinned | Select **Use automatic selection** or run `coswap auto on`. |
| The System theme picks the wrong colors | The background is detected once at startup. Detection is skipped under tmux, GNU screen, Windows, and the Linux console, which use Dark. Choose Dark or Light with Ctrl+T or `coswap theme dark`. |
| Codex reports that no saved account is available | Every eligible account is disabled, needs sign-in, or is at its usage limit. Check Watch and Auto-switch view, or switch to an account that is ready. |
| Resume cannot find a conversation | Open `coswap run -- resume --all` and check that the CLI is using the Codex home that owns the thread. For a thread using a different provider, use the official CLI for that provider. |
| The command is missing after installing | Open a new terminal and check that uv's tool directory is on `PATH` (`uv tool update-shell` adds it). |

`uv tool uninstall codex-swap-tui` removes both commands. Account state and
session history belong to Codex and its account manager, so retain those
directories when removing the app.
