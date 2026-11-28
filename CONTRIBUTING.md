# Contributing

Start with the [product specification](docs/PRODUCT.md) to understand the
menu and routing behavior. The [architecture notes](docs/ARCHITECTURE.md)
show where each responsibility lives. Keep user-facing commands consistent
with the [user guide](docs/USAGE.md).

## Development

Use Node.js 22.19 or later and npm. Install the locked dependencies with
lifecycle scripts skipped, then compile the TypeScript sources:

```sh
npm ci --ignore-scripts
npm run build
node dist/cli.js --help
node dist/cli.js
```

The last command opens the dashboard with the account pool for your current
environment. For development with account edits, use temporary
`CODEX_HOME` and `CODEX_MULTI_AUTH_DIR` directories with fixture entries.
The storage tests show how to set this up. Use synthetic account labels,
tokens, and conversations in committed files and bug reports.

## Verify a change

```sh
npm test
node scripts/verify-package.mjs
```

| Area | Verification |
| --- | --- |
| Account identity and edits | [Model tests](test/model.test.mjs) and [CLI lifecycle tests](test/cli.test.mjs) exercise duplicate-email workspaces, stale references, pinning, enabling, disabling, and removal. |
| Terminal interactions | [Dashboard tests](test/dashboard.test.mjs) exercise the menu, keyboard navigation, confirmation, cancellation, and theme preview. |
| Session launcher and routing | [Routing tests](test/rotation.test.mjs) exercise the version-checked launcher and sign-in adapters, the skipped install setup, a manual switch in one thread, and quota fallback with synthetic upstream responses. |
| Installable package | [Package verification](scripts/verify-package.mjs) checks allowed files, installs into a temporary prefix, and exercises the installed command. |

CI runs the portable build, tests, and package verification on macOS, Linux,
and Windows. For terminal handoff or compatibility changes, also follow
the [manual release checks](docs/RELEASING.md#manual-platform-checks). When
changing Codex or codex-multi-auth versions, recheck the compatibility
adapter and preserve shared history, account identity, and native login
behavior.

Keep fixes focused. Update the relevant docs when commands, menu behavior,
storage assumptions, or release requirements change. Include test evidence
and any platform checks still pending in review.
