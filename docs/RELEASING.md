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
   and the sdist only the include list in `pyproject.toml`. Review staged
   files and both archives for accidental local paths, credentials, quota
   records, or conversation data.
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
- Uninstall the test package and confirm the Codex home and saved pool remain
  available to their original tools.

Treat pending platform or browser checks as release work. Use the local
package and the test record to review behavior before moving from private
review to a public release.
