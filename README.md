# Codex Swap

A keyboard-driven account switcher and usage dashboard for Codex. Open
`codex-swap` to switch accounts, watch usage, see automatic selection,
add sign-ins, enable or disable accounts, remove saved entries, and change
the theme. Press ↑ or ↓, Enter, Escape, or q to navigate.

## Install from source

You need Node.js 22.19 or later, npm, and the official Codex CLI. The supported
backend versions for this release are Codex CLI 0.172.0 and codex-multi-auth
2.26.2. The latter comes in the package dependency tree.

Run these commands from a checkout on macOS, Linux, or Windows:

```sh
npm ci --ignore-scripts
npm run build
npm pack --ignore-scripts
npm install -g --ignore-scripts ./codex-swap-tui-0.1.0.tgz
codex-swap
```

If you already have a codex-multi-auth pool, the dashboard reads it. For an
empty setup, choose **Add account** and finish browser sign-in. To start a
managed Codex session, sign in to the official CLI with ChatGPT using its
file credential store. Codex Swap uses the same local Codex home for its
managed launches.

```sh
codex-swap list
codex-swap switch 2
codex-swap auto on
codex-swap run
codex-swap run -- resume --all
```

Switching pins a saved account and workspace for managed requests. Automatic
mode returns selection to the account router. The dashboard shows the
selected entry separately from the account that last served a request.
Disable takes an entry out of the pool. Remove requires a confirmation in
the dashboard, or `--yes` for script use. Removing an entry keeps local
conversation history and makes no remote sign-out request.

Watch reads quota data and displays reset times when the selected workspace
reports them. It does not generate prompts. Expired or unavailable quota
is labelled accordingly. Use a slot number from `list` when an email has
more than one saved workspace. Run `codex-swap help` for the command list.

## Tests and release checks

```sh
npm test
node scripts/verify-package.mjs
```

CI covers macOS, Linux, and Windows. Before publishing a release, exercise
Add account and a cancelled sign-in in a real terminal on each OS. Confirm
that the active Codex CLI accepts the launcher and that two account choices
can continue an open conversation. Fixtures cover account edits and an
in-process router with synthetic responses. CI uses no live account
credentials.

Uninstall with `npm uninstall -g codex-swap-tui`. Your saved account pool,
Codex configuration, and session files remain in their existing locations.
