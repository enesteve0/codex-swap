# Codex Swap

The [product specification](docs/PRODUCT.md) defines what the project is
meant to do. Keep the eight-action Claude Swap-inspired terminal workflow
focused on Codex accounts, workspace usage, and shared local conversation
history. Scheduled warmups are managed separately.

- Codex Swap is pure Python (`src/codex_swap`). Node appears only in `compat/`,
  the pinned codex-multi-auth test oracle; never add a runtime Node dependency.
- Read the [architecture notes](docs/ARCHITECTURE.md) before changing
  routing, credential handling, account selection, usage polling, the
  auto-switch engine, or resume. A live auto-switch engine (the `coswap auto`
  loop, or the dashboard's Auto-switch view once it goes live) owns the pins it
  writes and must hand them back on every stop path (in the dashboard, every
  quit, by key, mouse or footer click, goes through `quit_app`); never run
  either live against a real pool.
- Write the pool only through `codex_swap.pool.store.transaction`. Match
  changes to the saved account and workspace, and keep quota watching
  read-only; a live auto-switch engine refreshes expired candidates through
  the shared refresh protocol. Never advance `affinityGeneration` for a pool reorder
  (architecture, "Pool reorders"). Shared files and protocols must stay compatible with
  codex-multi-auth; prove a change against the oracle in `compat/`.
- Never write Codex's own `auth.json` or copy its login into the pool.
- Codex Swap's own state lives in its data root (`data_paths.py`):
  `settings.json`, the per-account metadata `accounts.json` (alias, threshold,
  priority, keyed by account identity), the directory mappings `mappings.json`
  (keyed by account identity, never a slot), the usage cache
  `cache/usage.json`, the session registry `sessions/` (each entry names its
  session account), the auto-switch engine's state `autoswitch_state.json`,
  `codex-swap.log`, and the files reserved for later phases.
  Write those atomically through `fsutil`, never into the pool, and keep tokens
  out of them and the log.
- `coswap upgrade` runs the user's own uv or pipx and makes no update check
  or release lookup. Tests use fake package managers; check a real upgrade
  only in a throwaway tool directory (`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`),
  never against the installed tool.
- Use test fixtures or an isolated Codex home for account writes. Keep
  credentials, saved user data, and live conversations out of the repo
  and artifacts.
- Follow [Contributing](CONTRIBUTING.md) for verification. Keep product and
  usage docs in sync with command or menu changes. Follow the
  [release checklist](docs/RELEASING.md) for packaging and platform checks.
