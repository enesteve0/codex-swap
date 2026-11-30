# Codex Swap

The [product specification](docs/PRODUCT.md) defines what the project is
meant to do. Keep the eight-action Claude Swap-inspired terminal workflow
focused on Codex accounts, workspace usage, and shared local conversation
history. Scheduled warmups are managed separately.

- Codex Swap is pure Python (`src/codex_swap`). Node appears only in `compat/`,
  the pinned codex-multi-auth test oracle; never add a runtime Node dependency.
- Read the [architecture notes](docs/ARCHITECTURE.md) before changing
  routing, credential handling, account selection, usage polling, the
  auto-switch engine, the menu bar, or resume. A live auto-switch engine (the
  `coswap auto` loop, the dashboard's Auto-switch view once it goes live, or the
  macOS menu bar with auto-switch on) owns the pins it writes and must hand them
  back on every stop path. In the dashboard, every quit, by key, mouse or footer
  click, goes through `quit_app`. In the menu bar (`menubar.MenuBar`) they are
  Quit (`on_quit`, which waits for the hand-back), the toggle going off, a
  threshold restart (the new engine starts only after the old one handed back),
  SIGTERM, SIGHUP and SIGINT (`terminate`, reached through `TerminationWatch`'s
  wakeup-fd thread, never the main thread), any end of the app through Cocoa
  (rumps' `before_quit`), an engine thread that ends on its own, and `purge`
  (which boots the launchd menu bar out before it deletes the data root, and
  refuses while any other live engine runs); every pool write the menu makes
  waits for a pending hand-back first.
  Never run any of them live against a real pool.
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
  the menu bar's `menubar_settings.json` (display choices and the auto-switch
  toggle), its worker stamp `menubar_worker.json` (pid and build) and its
  LaunchAgent `com.codexswap.menubar.plist` while Start at login is off,
  `codex-swap.log`, and the files reserved for later phases.
  Write those atomically through `fsutil`, never into the pool, and keep tokens
  out of them and the log.
- `coswap upgrade` runs the user's own uv or pipx and makes no update check
  or release lookup. Tests use fake package managers; check a real upgrade
  only in a throwaway tool directory (`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`),
  never against the installed tool.
- The menu bar's service layer is not isolated by a fixture HOME: launchctl
  addresses the real login session (`gui/<uid>`) and the wrapper app goes to
  the absolute `/Applications`. Never run `coswap menubar` (any flag) in
  development or tests, never run `launchctl`, `sfltool`, `osascript`, `open`,
  `defaults` or `killall`, and never write `~/Library/LaunchAgents`,
  `/Applications` or `~/Applications`. Call `launch_agent` and `app_bundle`
  with a fake `launch_agent.RUNNER` (`tests/launchd_fakes.py`) and temporary
  directories, and the menu bar app with a fake `menubar.RUNNER` (for
  `osascript` and `open`) and the fake rumps (`tests/rumps_fake.py`): never
  import the real rumps or PyObjC in a test, never start the GUI, and never
  instantiate a real `rumps.App`. On macOS `coswap purge` and `coswap upgrade`
  (when the build changed) reach launchd too: `purge` boots the real service
  out, and `upgrade` restarts a running one, whatever HOME or `UV_TOOL_DIR`
  says, so never run either as a command.
- Use test fixtures or an isolated Codex home for account writes. Keep
  credentials, saved user data, and live conversations out of the repo
  and artifacts.
- Follow [Contributing](CONTRIBUTING.md) for verification. Keep product and
  usage docs in sync with command or menu changes. Follow the
  [release checklist](docs/RELEASING.md) for packaging and platform checks.
