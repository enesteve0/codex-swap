# Codex Swap

Codex Swap is a keyboard-driven account switcher and usage dashboard for the
official Codex CLI. It brings the familiar Claude Swap terminal workflow to
Codex: pick a saved ChatGPT account and workspace, watch its usage, or let the
router select an eligible account while a managed conversation stays open.

The dashboard opens with `codex-swap`, or the short alias `coswap`. Use ↑ and ↓
(or the mouse) to move, Enter to select, Escape or ← to go back, and `q` to
quit from anywhere on the dashboard; `Ctrl+T` cycles the dark, light and auto
themes.

> **Status: pre-release (0.2.0.dev0).** The test suite passes in CI on macOS,
> Linux and Windows with Python 3.12 and 3.14. Hands-on use so far is on
> macOS only; the remaining hands-on checks are tracked in
> [issue #3](https://github.com/enesteve0/codex-swap/issues/3).

## Account risk

Read this before you save more than one account.

- **Deactivation:** OpenAI's [Terms of Use](https://openai.com/policies/terms-of-use/)
  forbid users to "circumvent any rate limits or restrictions". Accounts that one person
  used together to get past their usage limits have been deactivated.
- **Switching at the limit:** moving to another account because one has reached its
  limit can count as getting around those limits. The auto-switch engine (`coswap auto`,
  the Auto-switch view and the menu bar toggle) does this automatically.
- **Automated requests:** requests sent to many accounts at once, such as scheduled
  warmups, greetings or test probes from one computer, are the clearest sign of this.
  Codex Swap sends none of these; don't add them alongside it. While it runs, it does
  read every saved account's usage, with a read-only request at most once every three
  minutes per account.
- **No hiding:** Codex Swap cannot make multi-account use safe, and it does not try to
  hide it.

**Safe use:**
- one person's own accounts, such as a personal plan and a work seat, each kept for its
  own work;
- every colleague on their own seat and their own computer;
- more capacity bought from OpenAI.

## Quick start

Install Python 3.12 or later, [uv](https://docs.astral.sh/uv/), and the
official Codex CLI. Codex Swap works with Codex CLI 0.172.0 and later (last
checked with 0.175.0, which rejects unknown `-c` settings; every setting
`coswap run` passes is still accepted) and with the codex-multi-auth 2.26.2
account pool format.

Install the commands from GitHub:

```sh
uv tool install git+https://github.com/enesteve0/codex-swap
coswap
```

(`pipx install git+https://github.com/enesteve0/codex-swap` works too. To
develop, clone the repository and run `uv tool install .` in it; see
[Contributing](CONTRIBUTING.md).)

An existing codex-multi-auth account pool appears on first launch, with no
migration and no extra sign-in. For an empty setup, choose **Add account** and
finish browser sign-in.

```sh
coswap list
coswap switch 2
coswap switch --strategy best
coswap alias 2 work
coswap auto
coswap auto on
coswap run
coswap run -- resume --all
coswap run 2
coswap map 2 ~/work/client-app
```

Switching pins one saved account and workspace. Automatic mode lets the
router choose among eligible accounts. `coswap auto` watches usage and moves
the pin before the active account reaches its limit, as Claude Swap's
auto-switch does; when it stops it returns to automatic selection if that was
the mode before. The dashboard's Auto-switch view (`g`) runs the same engine
while it is open, in dry-run until you go live with `l`. All of these operate
within managed Codex sessions that use
the existing local conversation history. Managed sessions
also need the official Codex CLI's own ChatGPT login; see the
[user guide](docs/USAGE.md#set-up-accounts).

`coswap run 2` gives one terminal its own account, as Claude Swap's session
mode does: every request from that Codex session goes to account 2, while the
pool's selection and other terminals are unaffected. `coswap map 2 <dir>` makes
account 2 the default for `coswap run` in that directory and below it. Inside
such a session, account changes (switch, add, remove, swap, move, alias,
purge, and a live `coswap auto`) are refused, and `remove` refuses an account
a running session uses; see [Session accounts](docs/USAGE.md#session-accounts).

`coswap export accounts.json` writes your saved accounts with their logins to
a file, and `coswap import accounts.json` adds them on another machine (or
restores them on this one); `--force` overwrites accounts that are already
there. The file holds refresh tokens in plain text, so keep it private or
encrypt it (`coswap export - | gpg -c > accounts.json.gpg`). A refresh token
works once, so move accounts this way rather than share them: once two
machines use the same login, the first refresh on either signs the other out.
`coswap import-usage` hands one machine's usage readings (`coswap list --json`)
to another, so only one of them has to poll; see
[Back up and move accounts](docs/USAGE.md#back-up-and-move-accounts).

On macOS, `coswap menubar` puts Claude Swap's menu bar app in the menu bar:
the selected account and its 5h and 7d use in the title, every account's usage
in the menu, and a click to switch (a specific account, rotate, best or next
available), add (a Terminal window running `coswap add`), disable, enable or
remove an account, with the switch history and the settings beside them. It
hands the app to launchd, which keeps it running after the terminal closes,
starts it at login and restarts it after a crash; `--service-status`,
`--uninstall-service` and `--foreground` manage it. Auto-switching is off until
you turn it on in the menu or with `coswap menubar --auto-switch`: it then runs
the same engine as `coswap auto`, and returns its pin to automatic selection
whenever it stops. It needs the optional `menubar` extra:

```sh
uv tool install --force 'codex-swap-tui[menubar] @ git+https://github.com/enesteve0/codex-swap'
coswap menubar
```

See [Menu bar (macOS)](docs/USAGE.md#menu-bar-macos).

## Documentation

- [Product specification](docs/PRODUCT.md) explains the scope of the project,
  the eight menu actions, and what counts as a working release.
- [User guide](docs/USAGE.md) covers setup, commands, login recovery, and
  troubleshooting.
- [Architecture](docs/ARCHITECTURE.md) explains how account selection, quota
  display, and session continuity work.
- [Contributing](CONTRIBUTING.md) and [release checklist](docs/RELEASING.md)
  explain how to develop, verify, and package a change.
- [Python port plan](docs/PYTHON-PORT.md) records how the Python version was
  built to stay compatible with codex-multi-auth and Claude Swap.
- [Security](SECURITY.md) says what Codex Swap stores and sends, and how to
  report a vulnerability privately.

To upgrade, run `coswap upgrade` (or `coswap update`). It runs
`uv tool upgrade --reinstall codex-swap-tui` (`pipx upgrade codex-swap-tui` for
a pipx install), which fetches the latest commit for a GitHub install and keeps
the extras you installed, then says what landed: `upgraded` to a new version
or commit, or `still at` when nothing is new. For an install from a checkout,
update the checkout first (for example with `git pull`); `upgrade` then says
`rebuilt` or `unchanged`. Codex Swap never checks for new releases on its own.

Use `uv tool uninstall codex-swap-tui` to remove the commands. The shared Codex
home and account pool are independent of the package. Codex Swap's own
settings, aliases, directory mappings, usage cache and log live in its data
root (`coswap purge` removes them); see
[Settings, cache and log](docs/USAGE.md#settings-cache-and-log).

Codex Swap is an independent MIT-licensed project. See the [license](LICENSE)
and [notices](NOTICE.md).
