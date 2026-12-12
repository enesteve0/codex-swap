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

To add several logins in a row, answer `y` when a saved sign-in asks
`Add another account? [y/N]` in the terminal, after `coswap add` or the
dashboard's **Add account**. The next sign-in starts at once and asks the
browser for a fresh login instead of reusing its session; a login that is
already saved is updated in place. Any other answer stops, and the dashboard
comes back with the result. A cancelled or failed sign-in stops too. Ctrl-C at
the question quits Codex Swap, from the dashboard too; the logins already
saved stay. `coswap add` asks only when both stdin and stdout are a terminal.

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
coswap list                       Show every account with its usage and plan
coswap status                     Show the active account, mode and last routing
coswap switch                     Rotate to the next usable account
coswap switch 2                   Pin the workspace currently in slot 2
coswap switch dev                 Pin an account by its alias
coswap switch --strategy best     Pin the account with the most quota left
coswap auto                       Switch automatically before a limit (Ctrl-C stops)
coswap auto --dry-run --once      Show what auto-switch would do now, change nothing
coswap auto status                Show the mode and whether an auto-switch loop runs
coswap auto on                    Return to automatic selection
coswap watch                      Open the usage watcher
coswap run                        Start a managed Codex conversation
coswap run -- resume --all        Open the shared conversation picker
coswap run -- resume <thread-id>  Reopen a specific thread
coswap run 2                      Run Codex as account 2, in this terminal only
coswap run dev -- resume --all    The same by alias, with Codex's arguments after --
coswap map 2 ~/work/client-app    Make account 2 the default for run in that directory
coswap map                        List directory mappings
coswap unmap                      Remove the current directory's mapping
```

Open managed Codex in the project where you want to work. Use the dashboard
or another terminal to change the managed account. The switch takes effect
on subsequent requests. For work confined to a particular workspace, check
the pin before sending a prompt, or give the terminal its own account with
`coswap run <account>` (see [Session accounts](#session-accounts)). Pinning
applies to the shared pool, so changes can affect other managed terminal
sessions and a codex-multi-auth router that shares the pool; a session with
its own account is not affected.

In automatic mode, a request that an account rejects for its usage limit
moves to the next eligible account before any reply reaches Codex. Once a
reply has started, an interruption is shown as a failure and never replayed
on another account. In pinned mode the selected account is the only one used.

When the server rejects a request because the account's login was revoked,
that request ends there, in automatic mode too: Codex shows `Account 2
(you@example.com) needs sign-in — run coswap add 2. Your next request uses
another account.` and does not retry. Codex Swap never presents another account's login in the same request
right after a revocation, as codex-multi-auth does not, since that is how
several accounts get deactivated in a row. The next request skips the account
until you sign in again. A pinned account says only `Account 2
(you@example.com) needs sign-in — run coswap add 2`, since the pin has no
other account. Codex never mistakes a saved account's sign-in problem for its
own, so it never renews its own login because of one.

Codex Swap also never refreshes a saved account that holds the very login
Codex itself is signed in with (Codex refreshes that one). A pinned account
like that makes Codex show `Account 2 (you@example.com) is also Codex's own
sign-in, which Codex refreshes itself; sign it in again with coswap add 2 to
give the pool its own login.`; in automatic mode the request uses another
account. Give the account a login of its own with `coswap add <slot>`.

### Auto-switch

`coswap auto` is Claude Swap's auto-switch loop. Every minute (`--interval`,
`autoswitch.intervalSeconds`) it reads the selected account's usage from the
shared cache, fetching only what is due. When a window reaches its switch line
(`--threshold`, default 90%; `--weekly-threshold` gives the weekly window its
own line; `coswap threshold` sets one account's own line), it pins the account
with the most room. A target must be under every one of its lines and beat the
current account by `autoswitch.hysteresisPct` points, and proactive switches
are at least `--cooldown` seconds apart (300 by default). An account the
router has marked rate-limited, is cooling down or needs sign-in is never a
target, nor is one whose login the usage endpoint refused
([When the server refuses a login](#when-the-server-refuses-a-login)), and
such a marker on the pinned account is an immediate switch (a
brief network-error cooldown, which the router retries through, is not). If the
selected account's usage stays unreadable for `autoswitch.unhealthyTicks`
polls, it fails over. `--strategy` picks the target: `best` (default),
`weekly-first`, `consume-first` (use the account whose weekly window resets
soonest, even below the line) or `priority-consume-first` (`coswap priority`).

Routers refresh only the account they use, so while the loop keeps one account
pinned, the other accounts' saved tokens expire after some days. Before it
reads such an account's usage, a live run refreshes its token through the
same refresh lease codex-multi-auth uses, so the account stays a candidate
(`--dry-run` never does, and `--once` leaves it to a running live loop). A
login whose refresh token was revoked, whose refresh was interrupted and left
its lease behind, or that is also Codex's own sign-in, is quarantined until
you sign in again with `coswap add`. The selected account is left to the router, which refreshes
it on its next request. `list`, `status` and the dashboard never refresh a
token.

Each event is a timestamped line, or with `--json` one JSON object per line
(`poll`, `switch`, `no-switch` with a reason, `all-exhausted`, `sleep`,
`error`, `account-quarantined`, `account-unquarantined` and
`automatic-restored`). `--dry-run` only reports; it writes nothing to the pool
and refreshes no token. `--once` runs one check and exits with 0 (switched),
1 (error), 2 (nothing to do) or 3 (wanted to switch but could not), for cron
or a systemd timer.

A switch pins the chosen account, so managed sessions and a codex-multi-auth
router use it from their next request. A pin has no fallback, so the loop owns
the pins it sets: when it stops (Ctrl-C, SIGTERM, or SIGHUP when the terminal
closes) and the pool was in automatic mode before its first switch, it clears
its pin and automatic selection resumes at the account it last chose. If you
had pinned an account before, its pin stays, as Claude Swap's active account
does. If you pin another account or run `coswap auto on` while it runs, the
loop leaves your choice alone when it stops. If the loop is killed, the next
`coswap` command restores automatic selection for it. A `--once` switch keeps
its pin (`coswap auto on` returns to automatic). Only one live loop runs at a
time; `--dry-run` loops can always run, and a `--once` run while a loop is
live leaves the switching to the loop.

The dashboard's Auto-switch view (`g`) is Claude Swap's auto screen: the same
engine, run while the view is open. It always opens in dry-run, so opening it
never switches. The selected account's card marks the switch line on its bars
(┃); below it come the engine's badge (DRY-RUN or LIVE) with its threshold and
interval, the Pinned or Automatic mode, the accounts it would switch to ranked
best first ("Next best", with an account's own line when the lines differ), and
a timestamped log of its decisions. `l` asks for confirmation (Go live has
focus) and goes live; `l` again returns to dry-run, which hands an engine pin
back. `t` arms the threshold: ← and → step it by 1%, Enter applies it for this
session only (`settings.json` is never written). `a` returns a pinned pool to
automatic selection; a live engine then leaves your choice alone. Leaving the
view, quitting, Ctrl+C, closing the terminal or SIGTERM stops the engine, and a
live engine first returns its pin to automatic selection if the pool was
automatic before, as the loop does; Codex Swap waits for that before it exits
or saves your next account change. While a `coswap auto` loop is live, `l`
says so and the view stays in dry-run.

### Menu bar (macOS)

Claude Swap's optional menu bar app shows every account's five-hour and weekly
use in the macOS menu bar and switches with a click. It needs the `menubar`
extra (rumps, macOS only):

```sh
uv tool install --force 'codex-swap-tui[menubar] @ git+https://github.com/enesteve0/codex-swap'
coswap menubar
```

With pipx, `pipx install --force 'codex-swap-tui[menubar] @ git+https://github.com/enesteve0/codex-swap'`;
from a checkout, `uv tool install --force --reinstall '.[menubar]'` in it. If
the extra is missing, `coswap menubar` prints the command for the way you
installed Codex Swap.

The title shows the selected account (its alias, or the start of its email)
and its 5h and 7d use: `⇄ work · 42% · 13%`. The menu, top to bottom:

- **The status row** says whether auto-switch is off, running, or stopped, and
  how long ago the selected account's usage was read (`usage stale` once the
  reading is more than 15 minutes old). A stopped
  auto-switch also puts ⚠ in the title; click the row to restart it, and hover
  it for the reason it stopped.
- **One row per account**: the slot, the alias and email, `(disabled)`, then
  the 5h and 7d use with the time to each reset, and `(ahead)` when the week is
  being used faster than it passes. An account that cannot be read says why
  (`token expired`, `re-login needed`, `disabled`, or a refused login's
  `Needs sign-in`, `Workspace disabled`, `Account deactivated` or `Login
  refused`); hover it for the remedy.
  The selected account is checked. Click another to pin it, as `coswap switch
  N` does.
- **Rotate to next**, **Switch to best** and **Next available** are `coswap
  switch`, `coswap switch --strategy best` and `--strategy next-available`.
- **Add account…** opens a Terminal window running `coswap add` (browser
  sign-in) in the menu bar's profile. The new account appears in the menu once
  it is saved; answer `y` to `Add another account?` there to sign in more.
- **Disable / enable account** and **Remove account** (after a confirmation)
  act on the account you pick. In the first, a check mark means disabled.
- **Switch history** lists the last ten switches, manual and automatic, from
  `codex-swap.log`; **Open full log…** shows the log in Finder.
- **Settings**: show the account name in the title; which percentages the
  title shows (none, session 5h, weekly 7d, or both); how often the menu
  refreshes (30 seconds, 60 seconds or 5 minutes); **Auto-switch accounts**;
  the auto-switch threshold (80, 90, 95 or 98%, saved as `autoswitch.threshold`,
  the setting `coswap auto` reads); and **Start at login**.
- **Refresh now** and **Quit**.

Each action takes the same path as its command, with the same checks: a switch
from inside a `coswap run` session shell is refused, removing an account that a
`coswap run` session uses is refused, and if the accounts changed since the menu
was drawn (a reorder, a removal) the click asks you to open the menu again
instead of acting on another account. Results come as notifications, and
refusals as alerts.

The menu reads usage through the shared usage cache, so it makes no more
requests than `coswap list` would; while auto-switch runs, the engine does the
fetching and the menu only reads the cache. **Refresh now** runs one normal
pass. A switch made anywhere else (a command, the dashboard, the engine) shows
in the menu within a second.

`coswap menubar` hands the menu bar to launchd and returns: it keeps running
after you close the terminal, comes back at login, and is restarted if it
crashes. The first run registers it at login and says so; later runs start a
quit menu bar, move the service to a new install of `coswap`, restart one that
runs an older build, or report that it is already running. *Quit* in the menu
stops it until the next login; *Settings → Start at login* turns the login
start off (the LaunchAgent then waits in the data root and lasts the session).
A service switched off under System Settings → General → Login Items &
Extensions still starts when you ask, with a note that macOS will not start it
at login.

```sh
coswap menubar --service-status      # running? pid? starts at login? build? auto-switch on?
coswap menubar --auto-switch         # turn auto-switch on (--no-auto-switch: off)
coswap menubar --install-service     # register at login from this shell and (re)start it
coswap menubar --uninstall-service   # stop it and remove the LaunchAgent, wrapper app and logs
coswap menubar --foreground          # run attached to this terminal, for debugging
```

Auto-switching is off until you turn it on, with *Settings → Auto-switch
accounts* or `coswap menubar --auto-switch`. It runs the same engine as
`coswap auto`, with the same `autoswitch.*` settings, and notifies you of each
switch, a login it quarantined, all accounts at their limit, an error (each
message at most once an hour) and an engine that stopped. A menu bar with
auto-switch on is a live auto-switch engine: it owns the pin it sets and, when
it stops, returns that pin to automatic selection if the pool was automatic
before, as the loop does. That happens on *Quit*, when you turn auto-switch
off, when a new threshold restarts it, when launchd stops it (an uninstall, a
purge, or a restart after an upgrade), and on Ctrl-C or a closed terminal for
`--foreground`. A menu bar killed outright leaves the pin to the next `coswap`
command, which returns it. Only one live engine runs at a time: while a
`coswap auto` loop or the dashboard's Auto-switch view is live, the menu bar
says auto-switch could not start, and its status row offers a restart.

The service follows the shell that installed it: launchd does not inherit your
shell's environment, so the LaunchAgent carries the proxy and certificate
variables (`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, ...) and `CODEX_HOME`,
`CODEX_MULTI_AUTH_DIR` and `XDG_DATA_HOME`, so it manages the same pool and
data root. `--install-service` from a shell with other values says what
changed. Its log is `~/Library/Logs/com.codexswap.menubar.err`. The app runs
from a small wrapper, `/Applications/codex-swap Menubar.app`, so menu bar
managers (Ice, Bartender and others) can see its icon; set
`CODEX_SWAP_NO_BUNDLE=1` to run without it. A Homebrew or python.org
(framework) Python is known not to draw the icon on macOS 26 and later; the
command warns about it and names a uv-managed reinstall. `coswap upgrade`
restarts a running menu bar when the build changed, and `coswap purge` stops
it (so it returns its pin first) and removes the service, the wrapper app and
the logs too.

### Session accounts

`coswap run <num|email|alias> [-- <codex arguments>]` is Claude Swap's session
mode: it launches Codex as that saved account in this terminal only. Every
request from this Codex session goes to that account, whatever the pool's pin
or automatic selection says, and the session never writes the selection:
other terminals, the dashboard and a codex-multi-auth router keep the pool as
it was. It prints `Launching Account-2 (you@example.com) [session mode]` before
Codex starts. Codex Swap's notices go to stderr, since stdout belongs to Codex.

The session follows its account, not its slot: a `swap`, a `move`, another
account's removal, a token refresh or signing in again to it keeps the session
on the same account. (An entry saved by an old codex-multi-auth without a
stored record id is the exception: signing in again gives it a new identity,
so its session and mappings then treat it as gone.) If the account cannot serve a request (its limit is
reached, it is disabled, or it has been removed), the request
fails with `Pinned account 2 is currently unavailable (rate-limited); … the pin
was set by this session's launcher, so relaunch to select a different
account.` (or `The pinned account is currently unavailable (missing); …` once
the account is gone). If its login needs sign-in, it fails with `Account 2
(you@example.com) needs sign-in — run coswap add 2` (or, for a login that is
also Codex's own, the message above), and the session picks the account up
again once you have signed in. It never falls back to another account. A disabled
account is refused at launch, since every request would fail; enable it with
`coswap enable` first. An email shared by two workspaces is an error rather
than a question: use the slot or an alias.

Without an account, `coswap run` uses the current directory's mapping: the
nearest mapped directory above it, itself included. `coswap map <num|email|alias>
[path]` maps a directory (default: the current one), `coswap map` lists the
mappings with each account's current slot, and `coswap unmap [path]` removes
one. A mapping names the account, not its slot, so it follows a swap or move;
removing the account removes its mappings. With no mapping, `run` says
`No account mapped for <directory> — launching the default account.` and the
session follows the shared pool as before; if the mapped account no longer
exists, it says `Mapped account <email> no longer exists — launching the
default account.`

Inside a session with its own account, the commands Codex runs see
`CODEX_SWAP_SESSION` (the launcher's process id). As in Claude Swap, account
changes started from there are refused, because they would act on the shared
pool rather than on this session's account: `switch` (any form), `auto on`, a
live `coswap auto` (`--dry-run` still works), `add`, `remove`, `swap`, `move`,
`alias` and `purge`, and the same edits in a dashboard opened there. Reading
commands, `threshold`, `priority`, `enable`, `disable`, `map`, `unmap`, `config`
and `theme` still work, as in Claude Swap. The refusal applies only while that
session is running, so a stale exported variable never refuses, and a session
that follows the pool does not set it. It is best effort: Codex's
`shell_environment_policy` can keep the variable from the commands Codex runs.
Recovery of a stopped auto-switch loop's pin still runs at the start of every
command there.

While a session uses an account, `coswap remove` (and the dashboard's Remove,
and `add --slot` over it) refuses that account:
`Account-2 (you@example.com) has a live session-mode Codex instance (PID 4242).
Exit it first, then retry remove.` `coswap list` ends with the running sessions,
grouped by account and directory:
`● coswap run → Account-2 (you@example.com)   ~/work  (1 session)`, or
`● coswap run   ~/work  (1 session)` for a session that follows the pool.

The dashboard opens with stored readings. While the main menu, Switch
account or Watch accounts is open, it checks every three seconds and fetches
usage with read-only requests only when a reading is due. Each account is
asked at most once every three minutes, an idle account as rarely as every ten
minutes, and an account that answered with a rate limit less often still.
Every Codex Swap dashboard shares one usage cache, so opening several does not
add requests. While Auto-switch view is open its engine is the only one that
requests usage; the dashboard re-reads the selection and the cache every three
seconds without requesting. The main menu shows the selected account as a card and the others as one-line
rows (`5h 92% · 7d 63%`, `?` for a window without a reading, and `(ahead)` on
a weekly figure used well ahead of the week); the card's
bars mark the switch line with an amber tick (┃). Watch shows
every account as a card with a bar per window, for example
`5h ━━━━━━━━━━━━━━━━━━━━━━╸───────  76%  resets 2h 47m · 20:39`: whole-percent
usage, the time until the reported reset and, when the row has room, the
local clock time of the reset, with `(ahead of pace)` on a weekly bar used well
ahead of the week. Bars turn amber from 70% and red from 90%. As in Claude
Swap, an account's header carries its alias (`dev (you@example.com)`), the
workspace tag where `ui.orgTag` shows it (as in `list`), `th 85%` when the
account has its own switch line (`coswap threshold`), and the plan the last
reading named (`· Plus`, with its age once it is 12 hours old). A row whose
reading has just updated is highlighted for a moment. Rows never wrap: a long
name is shortened with `…` so the usage figures and a menu entry's action stay
whole.

- **usage unknown** on a bar: that window was not reported, or its reset has
  passed, even if the other window has data.
- **usage unavailable**: no usable reading for the account. After a failed
  request the card says why, in the words `list` uses, for example
  `usage unavailable · http-429`.
- A dimmed bar is stale: older than five minutes or kept after a failed
  refresh. The card header shows the reading's age, such as `· 12m ago`.
- An account that needs sign-in, has a disabled workspace or is cooling down
  shows that instead of bars, followed by its last reading. So does a login
  the usage endpoint refused, in `list`'s words, for example
  `⚠ Needs sign-in — coswap add 2 (token_revoked)`; its one-line row says
  `needs sign-in`.

`coswap list` prints each account as `2: dev (you@example.com) [Business]
(active) · Plus`: the alias, the workspace tag (by default only where two
accounts share an email; `config set ui.orgTag on|off|auto`; the dashboard
follows the same rule, except that its disable / enable rows, "Next best" and
switch notification name the email only, as Claude Swap's do), `(active)` for
the selected account, `(disabled)`, and the plan the last reading named. A
workspace label that already ends in its id is tagged once, as
`[Token account · id:9d9b5f]`; `--json` keeps the label as saved. Below
it come the windows the workspace reported, such as
`├ 5h:  42%   resets 21:50         in 2h 13m`, with `(ahead)` on a weekly
window used well ahead of the week and `· 12m ago` on a reading older than
three minutes. An account Codex Swap cannot read says why instead (for example
`re-login needed — sign in again: coswap add 3`, or for a login the server
refused `Needs sign-in — coswap add 3 (token_revoked)`) with its last reading,
and `usage unavailable (http-429)` names the last failure. `list` and `status`
read usage the way the dashboard does: from the shared usage cache, fetching
only the readings that are due. `list` also warns when two entries hold the
same login or report identical usage, and names running `coswap run`
sessions with their accounts. A reset time should be interpreted as reported by
the workspace.

### When the server refuses a login

The usage endpoint can refuse an account's saved login. Codex Swap then shows
the state and its fix in `list`, `status`, the dashboard and the menu bar, with
the code the server gave in parentheses (`usageErrorCode` in `--json`):

| State | What it means | What to do |
| --- | --- | --- |
| Needs sign-in | The server revoked the saved login (`token_revoked`, `token_invalidated`), for example after a sign-out everywhere or a password change. | Sign in again: `coswap add N`, or Add account › Sign in again. |
| Workspace disabled | The server reports the account's workspace deactivated (`deactivated_workspace`). | Ask the workspace's owner to reactivate it, or remove the account with `coswap remove N`. |
| Account deactivated | The server reports the ChatGPT account deactivated, suspended or deleted. | If the account is restored, sign in again with `coswap add N`; otherwise remove it. |
| Login refused | A 401 without a known reason. It may pass. | Wait, or sign in again with `coswap add N`. |

The last reading of such an account is never used to decide a switch: the
auto-switch engine never moves to it, and if it is the selected account, the
engine fails over as for an unreadable one. `switch` skips the first three
(and `--strategy best` all four). Codex Swap stops asking about the first
three until the login changes. A `Login refused`
account is asked again after 30 minutes, 2 hours and 6 hours; after that it
reads as Needs sign-in. Signing in again, or a router refreshing the login,
makes the next check read the account again. Nothing about it is written to
the account pool: the state lives in Codex Swap's usage cache.

### Dashboard keys

These are Claude Swap 1.2.0's keys. The mouse works too: a click on a menu
entry, a card, a button or a key in the footer does what its key does.

| Key | Where | Action |
| --- | --- | --- |
| ↑ ↓ (also `j` `k` on the main menu, Switch account and Watch accounts), Enter | Menus and lists | Move and choose. The cursor stops at the first and last rows. |
| Escape, ← | Submenus | Go back one level (no footer hint, as in Claude Swap). |
| `q` | Main menu and its submenus | Quit. Quitting stops the dashboard's polling and, after a live auto-switch engine has handed its pin back, the dashboard. |
| `s`, `w`, `g` | Main menu | Open Switch account, Watch accounts or Auto-switch view. |
| Enter | Switch account | Pin the highlighted account and go back to the main menu at once; a `Switched to …` notification follows. |
| `q`, Escape, `s` | Switch account | Go back without switching. |
| `q`, Escape | Watch accounts, Auto-switch view | Go back. |
| `f` | Main menu, Watch | Refresh usage now: also fetches readings older than three minutes that are not due yet. A younger reading, or an account waiting after a failure or a rate limit, is not asked again. |
| `s` | Watch | Show a cursor on the selected account. Enter pins the highlighted account and stays on Watch; Escape hides the cursor again. |
| `b` | Switch account | Best pick: pin the account with the most quota left (`coswap switch --strategy best`'s choice) and stay on the list. When no account has strictly more, nothing changes and a notification says why. |
| `l` | Auto-switch view | Go live (after a confirmation whose Go live button has focus), or back to dry-run. |
| `t`, then ← → and Enter | Auto-switch view | Adjust the switch threshold by 1% steps for this session only. |
| `a` | Auto-switch view, while pinned | Return to automatic selection. |
| Enter, `y`; `n`, Escape | Confirmations | Confirm; cancel. The action button (Remove, Go live) comes first and has focus, so Enter confirms; ← → move to Cancel. |
| Escape, `q`, Enter | A failed action's message | Close it. |
| Ctrl+T | Any screen | Cycle the theme: dark, light, auto. Each step is saved. |
| Ctrl+C | Any screen | Quit, as `q` does on the main menu. A second Ctrl+C while a live engine hands its pin back closes the dashboard at once; the process still ends only after the hand-back. |

Results such as `Switched to you@example.com` appear as short notifications.
Nothing on screen marks an action while it saves; another action asked for
meanwhile says `Another action is still running` and does nothing. Choosing
an account under Disable / enable account starts the change and returns to
the main menu at once; Remove account stays on its list, which drops the
removed account once the change is saved. A failed action opens a message
titled with the action (for example `Switch to account 2 — failed`) that says
why, without tokens or upstream details. Watch's title adds `snapshot 2m ago`
when the shown accounts have not been re-read for a minute, and
`refreshing 4s` while a usage refresh has taken more than one tick. A
highlighted account stays highlighted when a refresh reorders the list.

## Back up and move accounts

```sh
coswap export accounts.json                 # every account, to a file
coswap export accounts.json --account 2     # one account (slot, alias or email)
coswap export accounts.json --full          # whole stored rows (a backup for this machine)
coswap export - | gpg -c > accounts.json.gpg
coswap import accounts.json                 # skips accounts that already exist
coswap import accounts.json --force         # overwrites them
gpg -d accounts.json.gpg | coswap import -
```

The export file is plain JSON that holds the accounts' saved logins, refresh
tokens included: treat it as a credential. Keep it private, or encrypt it by
piping `export -` through a tool such as `gpg -c` (Codex Swap has no
encryption of its own, as Claude Swap has none). A file is written with mode
0600 and replaces, never follows, a symlink at that path, and
`Exported 3 account(s) to accounts.json` follows on stderr. `export -` writes
only the JSON to stdout. Either way the warnings go to stderr. Codex's own
login (`auth.json`) is never read or exported.

**Move, don't share.** A refresh token works once: each refresh replaces it.
An export copies it, so once two machines hold the same login, the first
refresh on either machine kills the other's copy, which then fails with
`invalid_grant`: the account needs sign-in there, and a live auto-switch loop
quarantines it. Use an export to move accounts to another machine (and stop
using them on the old one), or as a backup to restore on this machine. To use
an account on two machines, sign in on each with `coswap add`; `import-usage`
(below) can still share one machine's usage readings with the other.

**What travels.** The file carries `version` 1, `exportedAt`, `exportedFrom`
(`macos`, `linux`, `wsl` or `windows`), `swapVersion`, `encrypted: false`,
`activeAccountNumber` (the selected account's slot, when that account is in
the file) and `accounts`. Each account has its slot (`number`), `email`, its
`alias` when it has one, and its saved pool row (`row`). By default the row
keeps the login only: `recordId` (the identity this machine knows the account
by, so its alias keeps following it after the token rotates), `accountId`,
`accountIdSource`, `accountLabel`, `email`, `refreshToken`, `accessToken`,
`expiresAt`, `enabled`, `addedAt`, `workspaces` (each with its enabled flag),
`currentWorkspaceIndex` and `codexCliMirror`. `--full` keeps the whole stored
row, which adds the routing state the routers keep for this machine:
`lastUsed`, `lastSwitchReason`, `rateLimitResetTimes`, `coolingDownUntil`,
`cooldownReason`, `authInvalidatedAt` and `authInvalidationErrorCode`. As in
Claude Swap, thresholds, priorities, directory mappings and usage readings stay
on the machine. When exporting every account, one whose saved login names no
email is skipped with a notice; `--account` naming it is an error.

**Import.** `import` checks the whole file before it writes anything: a
malformed entry, or two entries for one account, changes nothing. Every
account is then written in one pool transaction, through the same write as a
sign-in. Each is matched to a saved account by its login identity, as
codex-multi-auth matches a sign-in: the account id and email, the email only
when it belongs to one account id, else the refresh token. Another workspace
of an email that has several is a new account.

- A saved account is skipped: `Skipped you@example.com (already exists, use --force)`.
- With `--force` its login is replaced in place: `Overwrote you@example.com (slot 2)`.
  It keeps its slot and its identity, so its threshold, priority, usage
  history and mappings stay, and so does this machine's rate-limit and
  cooldown state for it. The file's alias (or none) replaces the local one,
  and the account is enabled, as a plain `coswap add` sign-in to it leaves
  it (so a pinned account is never left disabled).
- An account whose saved refresh token is known dead is replaced without
  `--force`: `Replaced you@example.com (slot 2 needed sign-in: refresh token
  dead)`, or `… was quarantined: refresh token dead` when a live auto-switch
  loop quarantined that very token. A verdict on an older token, from before
  a refresh, does not count. With `--force` over a dead login, the output adds
  `└ cleared this slot's stored dead-token verdict`, and warns when the file
  holds the same token the verdict condemned.
- A new account is added after the last slot, in the file's order, enabled or
  disabled as in the file; its slot in the file is not kept, since a slot here
  is a position in the pool.

Import writes only the login: the routing state in a `--full` file stays
behind, and an existing selection (the pin, the mode and the router's
cursors) never changes. A fresh home (no saved accounts before the import)
starts at the file's active account, as in Claude Swap: the router's cursors
point at it, in automatic mode, never pinned, so `coswap list` and `status`
show it as selected. Codex Swap's router starts there; codex-multi-auth's own
router picks by its own score in automatic mode, whatever the cursor says. An alias another account already uses is dropped with a warning.
An entry that would give a second saved account the identity (record id and
workspace) of one already saved here is refused, and nothing is imported.
The output ends with `Done: 1 imported, 0 overwritten, 2 skipped` (and
`, 1 replaced (dead token)` when one was). If the selected account's login
was replaced, a note says that Codex sessions use it from their next request;
no switch is needed. A running `coswap run` session on a replaced account also
moves to the imported login at its next request, with a warning naming its
process. None of the three commands is refused inside a `coswap run`
session, as in Claude Swap.

### Share usage readings between machines

```sh
coswap list --json | ssh laptop coswap import-usage - --hold 600
```

Machines that hold the same accounts each spend the usage endpoint's request
budget on them. `import-usage` lets one machine poll and hand its readings to
the others. The input is `coswap list --json` output. Each row with
`usageStatus: "ok"` is matched to a saved account by the ids the server gave
it, the same on every machine that signed in to it: `email`, `accountId` and
`workspaceId` (never the email alone, since one email can have several
workspaces). It is adopted when it is newer than the reading already stored:
`Adopted usage for you@example.com → slot 2`, or `Kept slot 2's own reading
for you@example.com: it is newer`. Its age comes from `usageAgeSeconds`, so
the two machines' clocks never have to agree; a script that delays the
hand-over should add the delay to that field. Rows without usage, and
accounts not saved here, are skipped.

`--hold SECONDS` keeps every collector on this machine (`list`, `status`,
`auto`, the dashboard) from fetching those accounts for that long, and the
held reading stays trusted for switch decisions meanwhile, even once this
machine's saved token for the account has expired. A hold never runs
past the reading's earliest window reset, nor past an hour after the reading
was taken. Renew it with each hand-over, or lift it early with `--hold 0`;
when it lapses, the machine fetches for itself again.

## Command reference

| Command | Behavior |
| --- | --- |
| `coswap`, `tui` | Open the main menu (bare `coswap` only in a terminal). |
| `list [--json]`, `ls` | List every account with its usage, plan and states; see above. |
| `status [--json]` | Show the active (selected) account with its usage, the mode and the last routed account. |
| `switch [--strategy best\|next-available] [--json]` | Rotate to the next usable account (skipping disabled entries and any that need sign-in), or with `best` move to the account with strictly more quota left, or with `next-available` rotate past accounts at their limit. |
| `switch <num\|email\|alias> [--force] [--json]` | Pin that saved entry. Switching to the account already pinned changes nothing; `--force` pins it again and clears its rate-limit markers. The account must be Ready. |
| `watch` | Open Watch accounts over the main menu; Escape returns to the menu. |
| `auto [--once] [--dry-run] [--json] [--interval S] [--threshold PCT] [--weekly-threshold PCT] [--cooldown S] [--strategy NAME]` | Run the auto-switch loop, or one check with `--once`; see [Auto-switch](#auto-switch). Settings come from `settings.json`; flags override them for this run. |
| `auto status`, `auto on` | Print the mode, the selection and whether an auto-switch loop is running and owns the pin; or clear the pin (return to automatic selection). |
| `add [num\|email] [--slot N] [--alias NAME] [--yes]` | Add an account with browser sign-in, or sign in again to a saved entry. `--slot N` then moves it to slot N; if another account is there, it asks `Overwrite slot N? [y/N]` and removes that account on yes (`--yes` skips the question). `--alias` names it. Requires a terminal. When stdout is a terminal too, each saved sign-in then asks `Add another account? [y/N]`, and yes signs in the next account; the target, `--slot` and `--alias` apply to the first only. |
| `remove <num\|email\|alias> [--yes]`, `rm` | Remove the saved entry after `Are you sure …? [y/N]`. Without a terminal, `--yes` is required. Its alias, settings and directory mappings go with it. Refused while a `coswap run` session uses the account. |
| `enable <num\|email\|alias>`, `disable …` | Return a saved entry to routing, or hold it out (releasing its pin). |
| `alias [<num\|email> <name> \| <num\|email> --unset]` | Set, clear or list short aliases. An alias works anywhere a slot or email does. |
| `threshold [<num\|email> <pct> \| <num\|email> --unset]` | Set, clear or list an account's own switch-away line (50–99.9), which replaces `autoswitch.threshold` for that account. |
| `priority [<num\|email> <tier> \| <num\|email> --unset]` | Set, clear or list priority tiers (0–1000) for the `priority-consume-first` strategy. |
| `swap <a> <b>` | Exchange two accounts' slots in the shared pool. The selection, aliases and usage history keep their accounts. |
| `move <a> <slot>` | Put an account in a slot, trading places with the account there. |
| `config [list\|get KEY\|set KEY VALUE\|unset KEY\|path] [--json]` | Show or change settings in `settings.json`, with strict validation. `--json` works with `list` and `get`. |
| `theme [dark\|light\|auto]` | Open the Theme menu, or save `ui.theme` (`system` means auto). |
| `export <path\|-> [--account <num\|email\|alias>] [--full]` | Write every saved account (or one) with its login to a file (0600) or stdout; see [Back up and move accounts](#back-up-and-move-accounts). The file holds refresh tokens. |
| `import <path\|-> [--force]` | Add the file's accounts; skip saved ones, or overwrite them in place with `--force`. A saved login known to be dead is replaced without `--force`. |
| `import-usage <path\|-> [--hold S]` | Adopt another machine's newer usage readings from its `list --json`; `--hold` keeps this machine from fetching those accounts for S seconds (0 lifts it). |
| `purge [--yes]` | Remove Codex Swap's own data directory (settings, aliases, directory mappings, usage cache, sessions, log) and the old preferences file after a confirmation. On macOS a confirmed purge first stops the menu bar's service (which returns its auto-switch pin) and removes its LaunchAgent, wrapper app and logs. Refused while any other live auto-switch engine runs (a `coswap auto` loop, the dashboard's live Auto-switch view, a `menubar --foreground`): stop it first, so it returns its pin. The shared account pool and the Codex home are never touched. Refused while a `coswap run` session is live. |
| `run [num\|email\|alias] [-- <codex arguments>]` | Launch a local interactive Codex session, resume, or fork through the managed router. With an account (or the current directory's mapping), that account serves this terminal only; see [Session accounts](#session-accounts). Exits with Codex's exit code. |
| `map [<num\|email\|alias> [path]]` | Map a directory (default: the current one) to an account for `run`, or list the mappings. |
| `unmap [path]` | Remove a directory's mapping (default: the current directory). |
| `menubar [--auto-switch\|--no-auto-switch]` | macOS: start the menu bar app through launchd and return (first use registers it at login); `--auto-switch` turns its auto-switch on first. Needs the `menubar` extra; see [Menu bar (macOS)](#menu-bar-macos). |
| `menubar --install-service [--auto-switch\|--no-auto-switch]`, `--uninstall-service`, `--service-status`, `--foreground` | Register the menu bar at login from this shell and (re)start it; stop it and remove the LaunchAgent, its launchd override, the wrapper app, the logs and the worker stamp; report whether it is installed, running (with its pid and build) and set to start at login, and whether auto-switch is on; or run it attached to this terminal. |
| `upgrade`, `update` | Upgrade the installed commands with the tool that installed them: `uv tool upgrade --reinstall codex-swap-tui` for a uv install (a GitHub install moves to the latest commit, keeping its extras; an install from a checkout is rebuilt from that checkout, so update it first, for example with `git pull`), or `pipx upgrade codex-swap-tui`. Then it reports what is on disk: `upgraded: A -> B`, `rebuilt from <checkout>`, `unchanged: … update that checkout first`, or `still at`. Refused before anything runs when the checkout is gone; on Windows it prints the command to run instead. Takes no other options. |
| `help`, `--help`, `--version` | Show CLI help (each verb also has `--help`) or print the installed version. |
| `--debug` | Added to any command, before a `run` command's `--`: log details to stderr as well as to the log file. |

All commands in the first column start with `coswap` or `codex-swap`. A slot
is a position in the shared pool, so it can change after `swap`, `move`,
`remove` or a removal elsewhere; an email shared by two workspaces needs the
slot (at a terminal, `switch` and `remove` ask which one). Use `list --json`,
`status --json`, `switch --json` or `auto --json` for scripts and an
interactive terminal for the menus, sign-in, and managed Codex. Codex Swap refuses to run as root
outside a container.

JSON output starts with `"schemaVersion": 1`, which changes only when a
payload shape changes incompatibly; new fields are added, and an optional one
is absent rather than null. `list --json` keeps its earlier fields (`mode`,
`selected`, `lastRouted`, each account's `slot`, `workspace`, `health`,
`enabled` and `quota`) and adds Claude Swap's: `activeAccountNumber`, and per
account `number`, `active`, `alias`, `disabled`, `threshold`, `plan`,
`usageStatus` (`ok`, `unavailable`, `token_expired`, `relogin_required`,
`disabled`, `no_credentials`, `workspace_deactivated` or
`account_deactivated`), `usage` (`fiveHour` and `sevenDay` with
`pct`, `resetsAt`, `countdown` and `clock`, and weekly pace fields), its age,
and beside a null `usage` the last reading (`lastGoodUsage`) and the failure
(`usageError`, the server's `usageErrorCode` when it gave one, and
`usageRetryAt`; a login the server refused has `usageError` `auth-revoked`,
`workspace-deactivated`, `account-deactivated` or `auth-unknown`), plus
`duplicateAccountWarnings` and
`lockstepUsageWarnings` when there are any. Each account in `list --json` also
carries the ids the server gave it, `accountId` and `workspaceId` (added with
`import-usage`, which matches on them, in place of Claude Swap's
`organizationUuid`; never a token or the identity Codex Swap keys its own
files by). `status --json` adds `active` and
`totalManagedAccounts`. `switch --json` prints `switched`, `from`, `to`,
`strategy`, `reason`, `message` and `warnings`. `auto --json` prints one
event per line, each with `schemaVersion`, `event` and `ts`. In JSON mode an
error is printed to stdout as
`{"schemaVersion": 1, "error": {"type": ..., "message": ...}}` (on one line for
`auto`) and the command exits with status 1. Every command exits with 0 on
success, 1 on an error (including a usage error) and 130 when interrupted with
Ctrl-C (`run` exits with Codex's own status, `auto --once` with its outcome,
and `upgrade` with the package manager's).

`run` accepts only a new session, `resume`, or `fork`; other Codex commands
belong to the official `codex` command. It also refuses `-c` options that would
replace `openai_base_url`, `model_provider`, `model_providers.*`, or
`cli_auth_credentials_store`, because those settings send Codex through the
router. To use a specific Codex binary, set `CODEX_SWAP_REAL_CODEX_BIN` to its
full path; otherwise `codex` is found on `PATH`.

## Settings, cache and log

Codex Swap keeps its own files in its data root: `~/.codex-swap/` on macOS
and Windows, and `$XDG_DATA_HOME/codex-swap` (normally
`~/.local/share/codex-swap`) on Linux. Saved accounts stay in the Codex
account pool.

| File | Contents |
| --- | --- |
| `settings.json` | Your settings, such as the theme. |
| `accounts.json` | Each account's alias, switch-away threshold and priority, keyed by the account and workspace (not the slot), so they follow the account through a swap or move. |
| `cache/usage.json` | The usage readings every Codex Swap window shares, without any login token. |
| `mappings.json` | Directory mappings for `coswap run` (`coswap map`), keyed by the account and workspace, not the slot. |
| `sessions/` | One small file per running `coswap run` (its directory and session account), removed when it ends. |
| `autoswitch_state.json` | The auto-switch loop's cooldown, last switch, quarantined logins (by a hash of the token, never the token) and, while a live loop runs, the pin it owns and the mode before it. |
| `codex-swap.log` | Switches (by slot, never by email), failed usage requests and other notes, rotated at 1 MB with three older copies. The menu bar's Switch history reads the switches from it, and it logs each account's usage when it changes. |
| `menubar_settings.json` | The menu bar's display choices and its auto-switch toggle (macOS). |
| `menubar_worker.json` | The running menu bar's process id and build, so `coswap menubar` and `coswap upgrade` can tell an old build. |
| `com.codexswap.menubar.plist` | The menu bar's LaunchAgent while *Start at login* is off. |

On macOS the menu bar also keeps files outside the data root: its LaunchAgent
`~/Library/LaunchAgents/com.codexswap.menubar.plist`, its logs
`~/Library/Logs/com.codexswap.menubar.log` and `.err`, the wrapper app
`/Applications/codex-swap Menubar.app` (in the data root when `/Applications`
is not writable), and, when it runs without that app, a small `Info.plist`
beside the Python it runs (for notifications). `coswap menubar
--uninstall-service` and `coswap purge` remove all but the last.

The first time Codex Swap reads its settings, a theme saved by an earlier
version in `~/.config/codex-swap/preferences.json` is copied into
`settings.json` (System becomes auto; a `ui.theme` of `system` also reads as
auto). The old file is left in place and is
not read again.

`updates.check` is accepted, as in Claude Swap's settings, but has no effect:
Codex Swap has no update check and never looks up releases.

Add `--debug` to a command, for example `coswap --debug list`, to log more
detail and see it on stderr too. The log never contains login tokens.

`coswap purge` deletes this directory (and the old preferences file) after a
confirmation. Colors in `list` and the other commands follow `ui.theme`
(`auto` uses the dark colors there) and turn off with `NO_COLOR` or when the
output is not a terminal.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The dashboard is empty | Confirm the configured Codex home and account pool. Use Add account for a new setup. |
| `run` says it needs a file-backed ChatGPT login | Make sure the official CLI completed ChatGPT sign-in using file credential storage in the same Codex home. |
| Codex shows its "Sign in with ChatGPT" screen under `run` | Codex's own login has expired and could not be renewed. Sign in on that screen, or run `codex login`; your saved accounts are not affected. |
| A saved account shows Needs sign-in | Sign in again from Add account, using the existing entry and its selected workspace. |
| An account shows Workspace disabled, Account deactivated or Login refused | The usage endpoint refused its login; see [When the server refuses a login](#when-the-server-refuses-a-login). |
| An account needs sign-in soon after an export or import | The same login was in use on two machines, and a refresh on one killed the other's copy. Sign in again (`coswap add <slot>`) on the machine that lost it, or import a newer export there. Use exports to move accounts, not to share them. |
| `import` says the input is not UTF-8 text | It is probably an encrypted backup: decrypt it first, for example `gpg -d accounts.json.gpg \| coswap import -`. |
| A switch says the workspace changed | Reopen the picker or rerun `list` and select the current entry. |
| `remove` or `purge` says it asks for confirmation | Run it in a terminal, or add `--yes` in a script. |
| `switch <email>` says the email is ambiguous | The email has two workspaces; use the slot number from `list`, or an alias (`coswap alias 2 work`). |
| Auto-switch view stays pinned | Press `a` there, or run `coswap auto on`. A live view returns its own pin to automatic selection when it closes only if the pool was automatic before it went live. |
| `l` in Auto-switch view says another auto-switch engine is live | A `coswap auto` loop owns the pins (`coswap auto status` shows its pid). Stop it to go live here; the view keeps watching in dry-run. |
| `coswap auto` says another auto-switch engine is live | Another `coswap auto` loop is running (`coswap auto status` shows its pid). Stop it, or watch with `--dry-run`. |
| A pin stays after `coswap auto --once` | A single check keeps its pin; run `coswap auto on`. The loop returns to automatic selection when it stops. |
| The auto theme picks the wrong colors | The background is detected once at startup. Detection is skipped under tmux, GNU screen, Windows, and the Linux console, which use dark. Choose dark or light with Ctrl+T or `coswap theme dark`. |
| Codex reports that no saved account is available | Every eligible account is disabled, needs sign-in, or is at its usage limit. Check Watch and Auto-switch view, or switch to an account that is ready. |
| Codex says `Account 2 (…) needs sign-in — run coswap add 2` (with `Your next request uses another account.` when the pool is automatic) | The server revoked that account's login, its refresh token was refused (revoked, expired, or already used on another machine), or a refresh of it was interrupted. Run `coswap add 2`; the pin, a session and its mappings stay with the account. Codex's own login is not affected. |
| Codex says `Account 2 (…) is also Codex's own sign-in`, an account's usage note says so, or `codex-swap.log` says `Not refreshing account #2: its login is also Codex's own sign-in` | That saved account holds the same login as Codex itself (codex-multi-auth can copy Codex's login into the pool). Codex Swap leaves it for Codex to refresh, since refreshing it here would sign Codex out, and a live auto-switch loop quarantines it. Run `coswap add 2` to give the saved account a login of its own. |
| A command says the shell is inside a coswap run session | It was started from a Codex session with its own account, where account changes are refused. Run it from a normal shell, or `unset CODEX_SWAP_SESSION`. |
| `remove` says an account has a live session-mode Codex instance | A `coswap run` session uses that account. Exit it, then remove the account. |
| Codex says the pin was set by this session's launcher | The session's account cannot serve requests now. Wait for its reset, sign in again, or exit and run another account (`coswap run <account>`). |
| Resume cannot find a conversation | Open `coswap run -- resume --all` and check that the CLI is using the Codex home that owns the thread. For a thread using a different provider, use the official CLI for that provider. |
| A usage reading looks old | An idle account is asked about every ten minutes, and an account that hit the usage endpoint's rate limit waits longer. Press `f` to fetch every reading older than three minutes. Failed requests are recorded in `codex-swap.log`. |
| The command is missing after installing | Open a new terminal and check that uv's tool directory is on `PATH` (`uv tool update-shell` adds it). |
| `upgrade` says the checkout no longer exists | The commands were installed from a checkout that has moved or been deleted. Run the command it prints (`uv tool install --force --reinstall .` for uv) from the checkout's current location. |
| `coswap menubar` asks for the 'menubar' extra | Run the command it prints: it installs the extra the way you installed Codex Swap (from GitHub, a package index or your checkout). |
| The menu bar says auto-switch could not start | Another live auto-switch engine owns the pins: a `coswap auto` loop or the dashboard's Auto-switch view (`coswap auto status` shows its pid). Stop it, then click the menu's first row to restart. Hover that row for the reason. |
| A menu bar action says the account or workspace has changed | The accounts moved (a swap, move or removal) after the menu was drawn. Open the menu again. |
| The menu bar is running but no icon appears | On macOS 26 and later a framework Python (Homebrew, python.org) does not draw it; reinstall with a uv-managed Python: the warning prints the command (`uv tool install --managed-python --force --reinstall …` with your install's source). `~/Library/Logs/com.codexswap.menubar.err` has the warning. |
| `upgrade` could not detect the install method | The commands were not installed with `uv tool` or pipx (for example with `pip install -e .`). Use one of the commands it prints from your checkout, or `git pull` for an editable install. |
| uv says "Nothing to upgrade" during `upgrade` | That is uv's wording for an unchanged version. The line `upgrade` prints after it (`rebuilt`, `unchanged` or `upgraded`) says what changed on disk. |

`uv tool uninstall codex-swap-tui` removes both commands. Account state and
session history belong to Codex and its account manager, so retain those
directories when removing the app. Codex Swap's own settings, aliases, directory
mappings, usage cache and log stay in its data root until you delete that directory or run
`coswap purge` first.
