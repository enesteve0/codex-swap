# Codex Swap

Codex Swap is a keyboard-driven account switcher and usage dashboard for the
official Codex CLI. It brings the familiar Claude Swap terminal workflow to
Codex: pick a saved ChatGPT account and workspace, watch its usage, or let the
router select an eligible account while a managed conversation stays open.

The dashboard opens with `codex-swap`. Use ↑ and ↓ to move, Enter to select,
Escape to go back, and `q` to quit from the main menu.

## Quick start

Install Node.js 22.19 or later, npm, and the official Codex CLI. The current
compatibility baseline is Codex CLI 0.172.0 and codex-multi-auth 2.26.2. The
account manager comes with the dependency tree.

From a checkout on macOS, Linux, or Windows:

```sh
npm ci --ignore-scripts
npm run build
npm pack --ignore-scripts
npm install -g --ignore-scripts ./codex-swap-tui-0.1.0.tgz
codex-swap
```

An existing codex-multi-auth pool appears on first launch. For an empty
setup, choose **Add account** and finish browser sign-in. Starting a managed
session also requires a file-backed ChatGPT login in the official Codex CLI.

```sh
codex-swap list
codex-swap switch 2
codex-swap auto on
codex-swap run
codex-swap run -- resume --all
```

Switching pins one saved account and workspace. Automatic mode lets the
router choose among eligible accounts. Both operate within managed Codex
sessions that use the existing local conversation history.

## Documentation

- [Product specification](docs/PRODUCT.md) explains the scope of the project,
  the eight menu actions, and what counts as a working release.
- [User guide](docs/USAGE.md) covers setup, commands, login recovery, and
  troubleshooting.
- [Architecture](docs/ARCHITECTURE.md) explains how account selection, quota
  display, and session continuity work.
- [Contributing](CONTRIBUTING.md) and [release checklist](docs/RELEASING.md)
  explain how to develop, verify, and package a change.
- [Python port plan](docs/PYTHON-PORT.md) tracks the in-progress rewrite in
  Python.

Use `npm uninstall -g codex-swap-tui` to remove an npm installation. The
shared Codex home and account pool are independent of the package.

Codex Swap is an independent MIT-licensed project. See the [license](LICENSE)
and [notices](NOTICE.md).
