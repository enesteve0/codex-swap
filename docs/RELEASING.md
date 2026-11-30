# Release checklist

The current repository is for private review. Public distribution follows
a separate release decision after the source and package are reviewed.

## Build and inspect the package

1. Review the [product acceptance criteria](PRODUCT.md#acceptance-criteria)
   against the intended change.
2. Set the version in [`pyproject.toml`](../pyproject.toml) and refresh the
   lockfile with `uv lock`. The CLI version output and the package check read
   it from the installed metadata.
3. Verify from a clean checkout using the lockfile:

   ```sh
   uv sync --locked
   npm ci --ignore-scripts --prefix compat
   uv run pytest -q
   uv run python scripts/verify_python_package.py
   uv build
   ```

4. Confirm the wheel contains only the `codex_swap` package and its metadata,
   and the sdist only the include list in `pyproject.toml`. The package check
   also confirms the optional `menubar` extra (`rumps>=0.4.0`, macOS only);
   `uv lock` resolves it from PyPI (rumps and PyObjC's Cocoa bindings).
   Review staged files and both archives for accidental local paths,
   credentials, quota records, or conversation data.
5. Confirm that the [CI matrix](../.github/workflows/ci.yml) passed for the
   exact release commit. A green matrix verifies automated scenarios and
   the package install. Record the manual results separately.

## Manual platform checks

Complete the following on macOS, Linux, and Windows with the supported
Codex CLI and a test account pool. Record the OS, Python and CLI versions,
commit, and pass or fail for each platform.

- Install the built package into the target terminal environment. Check
  `codex-swap --version` and `coswap --version`, open the dashboard, and
  exercise its keyboard and mouse navigation (a click on a menu entry, a card
  and a footer key) and its quit path.
- Complete browser sign-in through **Add account**. Verify the intended
  workspace appears. Test cancelling a second sign-in and confirm the
  dashboard returns without a new entry.
- Check Watch for reported usage, reset labels, and an unavailable reading.
  Exercise switch, automatic selection, disable and enable, and removal
  using disposable accounts.
- With the official CLI's own ChatGPT login valid, open a managed Codex
  session, send a turn, and switch accounts between turns. Verify the same
  thread continues. Reopen a representative saved conversation with
  `coswap run -- resume --all`. Check an explicit thread ID when testing
  imported or compressed history.
- With a codex-multi-auth router using the same pool, confirm that a pin set
  in Codex Swap is followed and that neither tool reports a locked or
  unreadable pool.
- On a test pool, run `coswap auto --dry-run --once`, then a live
  `coswap auto` with a low `--threshold` so it switches. Stop it with Ctrl-C
  (and on macOS and Linux with SIGTERM, and by closing the terminal), and
  confirm `coswap auto status` shows automatic mode with no loop running. Kill
  a live loop and confirm the next `coswap list` restores automatic selection.
- With a test install made from a checkout (`uv tool install .`), run
  `coswap upgrade` once unchanged and once after a change in that checkout,
  and confirm it says `unchanged` and then `rebuilt`. On Windows it prints the
  command to run instead.
- macOS menu bar, on the release machine only: it registers a real
  LaunchAgent and builds `/Applications/codex-swap Menubar.app`. Use a test
  pool of disposable accounts, never a copy of your real pool: a refresh
  token works once, so the first refresh in a copy (the live engine in steps
  6 to 8 refreshes expiring logins) signs that account out of the real pool.
  In the shell you run these from, point `CODEX_MULTI_AUTH_DIR` at an empty
  scratch directory and sign the accounts in with `coswap add`; the service,
  Add account's Terminal and every `coswap` run from that shell follow it.
  The data root does not: on macOS it is always `~/.codex-swap`, so the
  threshold set in step 4 is your real `autoswitch.threshold` (note it first
  and set it back after), and a live `coswap auto` loop or dashboard
  Auto-switch view on your real pool would make the menu bar's engine fail
  to start (they share `autoswitch_state.json`). From step 2 on, the steps
  write: the installed tool (2, 8), the LaunchAgent and the wrapper app, the
  test pool, and `~/.codex-swap` (usage cache, log, settings). Step by step:
  1. Note `ls ~/Library/LaunchAgents` (with `shasum -a 256` of each file) and
     whether `/Applications/codex-swap Menubar.app` exists.
  2. Install the extra from the checkout:
     `uv tool install --force --reinstall '.[menubar]'`.
  3. Run `coswap menubar`. It says `Menu bar started (pid N).`, names the
     plist and the logs, and warns `auto-switch: off`. The ⇄ icon appears with
     the selected account and its 5h and 7d use (check it with a menu bar
     manager such as Ice or Bartender too).
  4. Look at the menu: the status row (`Auto-switch off · usage read …`),
     one row per account with its use and reset times, the selected one
     checked. Rotate to next, Switch to best and Next available each switch
     with a notification; Switch history lists them and Open full log… shows
     the log in Finder; Add account… opens Terminal on `coswap add`; Disable /
     enable and Remove (cancel once, then confirm on a disposable account)
     act on the account picked. In Settings, change the name, the title
     percentages, the refresh interval and the threshold (`coswap config get
     autoswitch.threshold` shows it), and turn Start at login off and on (the
     plist moves between `~/Library/LaunchAgents` and the data root).
  5. `coswap menubar --service-status` shows it running with its pid, whether
     it starts at login, its build, and whether auto-switch is on.
  6. Turn on Settings → Auto-switch accounts with the threshold at 80% so it
     switches. An "Auto-switched account" notification comes, and `coswap auto
     status` shows a live loop with the menu bar's pid. Turn it off: `coswap
     auto status` shows automatic mode and no loop. Turn it on again and,
     while it owns a pin, run `coswap menubar --uninstall-service`, then check
     `coswap auto status` shows automatic mode and no loop: the SIGTERM
     hand-back under the real Cocoa run loop. Run `coswap menubar` again.
  7. Start a live `coswap auto` in another terminal (with the same
     `CODEX_MULTI_AUTH_DIR`), then turn auto-switch on
     in the menu: a notification says it could not start, the status row
     offers a restart, and the title shows ⚠. Stop the loop and click the row.
  8. `coswap menubar --auto-switch` restarts it with auto-switch on; `coswap
     upgrade` after a change in the checkout says `Menu bar restarted onto …`.
  9. Quit from the menu: the icon goes, `coswap auto status` shows no loop,
     and `--service-status` shows it stopped. `coswap menubar` starts it again.
  10. `coswap menubar --uninstall-service`: the LaunchAgent, the logs and the
      wrapper app are gone. Compare `~/Library/LaunchAgents` with step 1.
- Uninstall the test package and confirm the Codex home and saved pool remain
  available to their original tools.

Treat pending platform or browser checks as release work. Use the local
package and the test record to review behavior before moving from private
review to a public release.
