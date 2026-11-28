# Release checklist

The current repository is for private review. Public distribution follows
a separate release decision after the source and package are reviewed.

## Build and inspect the package

1. Review the [product acceptance criteria](PRODUCT.md#acceptance-criteria)
   against the intended change.
2. Keep the version consistent in [`package.json`](../package.json) and the
   lockfile. The CLI version output and the package verification script read
   it from `package.json`. Update the install example in the README for a new
   package filename.
3. Verify from a clean checkout using the lockfile:

   ```sh
   npm ci --ignore-scripts
   npm test
   node scripts/verify-package.mjs
   npm pack --dry-run --ignore-scripts
   npm pack --ignore-scripts
   ```

4. Confirm the package contains the compiled CLI, README, license, notice,
   and manifest. Review staged files and the tarball for accidental local
   paths, credentials, quota records, or conversation data.
5. Confirm that the [CI matrix](../.github/workflows/ci.yml) passed for the
   exact release commit. A green matrix verifies automated scenarios and
   the package install. Record the manual results separately.

## Manual platform checks

Complete the following on macOS, Linux, and Windows with the supported
Codex CLI and a test account pool. Record the OS, Node and CLI versions,
commit, and pass or fail for each platform.

- Install the packed command into the target terminal environment. Check
  `codex-swap --version`, open the dashboard, and exercise its keyboard
  navigation and quit path.
- Complete browser sign-in through **Add account**. Verify the intended
  workspace appears. Test cancelling a second sign-in and confirm the
  dashboard returns without a new entry.
- Check Watch for reported usage, reset labels, and an unavailable reading.
  Exercise switch, automatic selection, disable and enable, and removal
  using disposable accounts.
- Open a managed Codex session and switch accounts between turns. Verify
  the same thread continues. Reopen a representative saved conversation
  with `codex-swap run -- resume --all`. Check an explicit thread ID when
  testing imported or compressed history.
- Uninstall the test package and confirm the Codex home and saved pool remain
  available to their original tools.

Treat pending platform or browser checks as release work. Use the local
package and the test record to review behavior before moving from private
review to a public release.
