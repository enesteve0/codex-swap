# Product specification

## Purpose

Codex Swap brings the eight commands of the Claude Swap terminal menu to
people who use Codex with more than one saved ChatGPT account or workspace.
The first release should make the common workflow straightforward: choose
an account, understand its current allowance, and continue work in the
same local conversation.

The product is a reusable terminal application for macOS, Linux, and Windows.
Codex remains the agent. Codex Swap supplies account selection, quota display,
and a managed launch path. It is written in Python and shares the codex-multi-auth
account pool, so an existing pool and router keep working alongside it. The
commands are `codex-swap` and the short alias `coswap`, installed from GitHub
(or a checkout); `coswap upgrade` upgrades them with the tool that installed
them, and there is no update check. An optional
macOS menu bar app (`coswap menubar`, Claude Swap's) shows each account's usage
and switches, adds, disables and removes accounts from the menu bar, with the
same auto-switch engine when it is turned on; launchd keeps it running. A web
dashboard is outside the first release. Codex Swap sends no scheduled greetings,
synchronized warmups or probes across accounts. Apart from refreshing a saved login before
switching to it, its only request to an account it is not using is the read-only usage
reading, at most once every three minutes per account.

**Account risk.** OpenAI's terms forbid getting around rate limits. Accounts that one
person used together to get past their usage limits have been deactivated, and the
auto-switch engine switches at the limit automatically. Requests sent to many accounts at
once are the clearest sign of multi-account use. The product never hides multi-account
use. The README's "Account risk" section is the user-facing version of this note; keep the
two in step.

## Main menu

The order is part of the familiar flow. Keep navigation usable with arrow
keys, Enter and Escape, and with the mouse; as in Claude Swap, a list's cursor
stops at its first and last rows. The keys are Claude Swap 1.2.0's:
`q` quits from anywhere on the main menu, its submenus included; Escape and ←
go back a level; on Switch account, Watch accounts and Auto-switch view `q`
goes back like Escape. The dashboard shows the accounts panel above the menu
(the selected account as a full card with usage bars, the others as one-line
rows, each with Claude Swap's alias, `th N%`, plan and pace markers) and a
Pinned or Automatic badge with the selected and last routed slots. Hotkeys:
`s` Switch, `w` Watch, `g` Auto-switch view, `f` refresh usage now, and
`Ctrl+T` to cycle the theme from any screen. Results appear as short
notifications; an action asked for while another runs says so, and a failed
action opens a message that says why; nothing else marks an action while it
runs. Rows never wrap: long names are shortened so usage figures stay whole.
The workspace tag follows `ui.orgTag`, as in `coswap list`, except on the
disable / enable rows, in "Next best" and in the switch notification, which
name the email only, as Claude Swap's do. A card without usage says why, in
the words `coswap list` uses.

Codex-only parts of the dashboard, with no Claude Swap equivalent: the
Pinned/Automatic row, the accounts panel's fit to the terminal height with its
"… N more" line, browser sign-in under Add account, and `a` on Auto-switch
view.

| Action | Expected behavior |
| --- | --- |
| Switch account | List saved entries by slot, email, and workspace. Pin the exact selected entry for the next request in a managed session and return to the menu at once, with a `Switched to …` notification. Surface an unavailable entry clearly. `b` (Best pick) pins the account with the most quota left, as `coswap switch --strategy best` chooses it, and stays on the list; when no account has strictly more, it changes nothing and says so. |
| Watch accounts | Show five-hour and weekly usage, reported reset times, and account health for every account. Mark unavailable readings, missing individual windows, and stale cached readings separately. Use read-only quota requests. Opens as a monitor without a cursor; `s` arms selection, Enter pins the highlighted account and stays on Watch, and Escape disarms before leaving. |
| Auto-switch view | Claude Swap's auto screen: the selected account's card with the switch line marked on its bars, the auto-switch engine running in dry-run (a DRY-RUN or LIVE badge and its threshold), the Pinned or Automatic mode with the selected and last routed entries, the accounts it would switch to ranked best first ("Next best"), and a log of its decisions. It opens in dry-run, so opening it never switches; `l` goes live after a confirmation, and `l` again returns to dry-run. `t` then ← and → adjust the threshold for this session only. `a` returns a pinned pool to automatic mode. The engine runs only while the view is open: leaving it, quitting, Ctrl+C, closing the terminal or SIGTERM stops it, and a live engine first returns its pin to automatic selection if the pool was automatic before. |
| Add account | Start browser sign-in for a new account or a selected saved entry. After each sign-in that saved a login, ask `Add another account? [y/N]` in the terminal, as `coswap add` does; yes starts the next sign-in, for a new account. Return to the dashboard after the last sign-in finishes or is cancelled; Ctrl-C at the question quits instead. |
| Disable / enable account | Take the selected saved entry out of routing or return it to the pool while preserving its login. Clearing the pin on a disabled entry restores automatic selection. Choosing an entry starts the change and returns to the main menu at once, as in Claude Swap. |
| Remove account | Ask for confirmation using the exact account and workspace, with Remove first and focused as in Claude Swap 1.2.0 (`n` or Escape cancels). Remove the saved entry from the pool, preserve local history, and clear its pin if selected. The account list stays open, as in Claude Swap, and drops the removed entry once the change is saved. |
| Theme | Choose dark, light, or auto; the saved choice is marked. Enter applies and saves it at once, without a preview. `Ctrl+T` cycles dark, light and auto from any screen and saves each step. Auto follows the terminal's light or dark background, detected once when the dashboard starts, and falls back to dark. |
| Quit | Exit the dashboard and stop its quota polling. Open Codex sessions remain independent of the dashboard. |

While the main menu, Switch account or Watch accounts is shown, the dashboard
checks every three seconds and refreshes usage with read-only quota requests
when a reading is due: at most once per account every three minutes, and less
often for idle accounts. The account cards stay current. While Auto-switch
view is open its engine is the only thing that requests usage; the dashboard
re-reads the selection and the shared usage cache every three seconds without
requesting. Polling stops when the dashboard quits or hands over to browser
sign-in. A highlighted account stays
highlighted when a refresh reorders the list.

Treat a saved entry's account identity and selected workspace as its target.
An email may identify more than one workspace, and a slot is a display
position that can change after removal or reordering. Revalidate the
selection before applying an edit. Report a stale selection and ask the user
to choose again.

## Routing and conversations

- **Selected** shows the saved pin in pinned mode or the current pool cursor
  in automatic mode. **Last routed** shows observed routing activity when
  available.
- **Pinned mode** directs managed requests to the selected account. If it
  cannot serve a request, the user can switch or return to automatic mode.
- **Automatic mode** gives the router responsibility for eligibility and
  retry decisions. A confirmed quota rejection before output can move a
  request to another eligible account. Once output may have started, preserve
  the interruption as a user-visible failure.
- **Auto-switch** (`coswap auto`, Claude Swap's engine) watches the selected
  account's usage and pins another account before a window reaches its switch
  line. It only targets accounts the router could route a pin to. A live loop
  owns the pins it sets: when it stops, it returns to automatic selection if
  that was the mode before its first switch, and leaves a pin the user chose
  alone. The next command recovers a loop that was killed. `--dry-run` only
  reports, and `--once` keeps its pin. Auto-switch view runs the same engine,
  in dry-run until the user goes live, and only while it is open. The macOS
  menu bar runs it live while its auto-switch is on, and returns its pin the
  same way on every stop (Quit, the toggle, a new threshold, launchd stopping
  it). Only one live engine owns the pins at a time.
- **Session accounts** (`coswap run <account>`, Claude Swap's session mode)
  route one terminal's managed session to one account, by account identity,
  without changing the pool's selection; it fails rather than falls back when
  that account cannot serve. `coswap map` makes an account the default for
  `run` in a directory. From inside such a session, account changes are
  refused, and `remove` refuses an account a running session uses.
- **Moving accounts** (`coswap export`, `import` and `import-usage`, Claude
  Swap's transfer commands) carry saved logins to another machine or into a
  backup, and one machine's usage readings to another. The export file holds
  refresh tokens; an import writes every account in one pool transaction,
  matched by login identity, and never changes an existing selection; a
  fresh home starts at the exported active account, never pinned.
- Managed launches keep conversations in the existing Codex home. Users
  should be able to reopen ordinary, imported, and compressed threads under
  their original IDs. Resuming a thread uses the same provider metadata that
  Codex recorded.
- Use plain, distinct states for missing data, stale data, disabled accounts,
  and invalid credentials. A local **Ready** label means the entry passes
  local checks. The router and the workspace evaluate live availability and
  model access.

## Acceptance criteria

A release is ready when all eight actions are reachable and keyboard
operable, and:

1. An existing account pool appears without a migration or an extra sign-in.
   An empty pool provides a direct path to Add account.
2. A switch or removal involving duplicate emails affects only the chosen
   workspace. Cancelling a destructive action leaves the pool unchanged.
3. Watching usage, on Watch or the main menu, makes no model request and
   presents stale or missing quota data accurately.
4. An account can change between turns in one managed conversation. An
   eligible fallback can handle a confirmed quota rejection without creating
   a new conversation. A partial response is never replayed across accounts.
5. The package installs and the terminal, login, and resume workflows pass on
   all three target platforms. See the
   [release checklist](RELEASING.md) for automated and manual checks.
