# Codex Swap

The [product specification](docs/PRODUCT.md) defines what the project is
meant to do. Keep the eight-action Claude Swap-inspired terminal workflow
focused on Codex accounts, workspace usage, and shared local conversation
history. Scheduled warmups are managed separately.

- Read the [architecture notes](docs/ARCHITECTURE.md) before changing
  routing, credential handling, account selection, or resume.
- Reuse the account manager's storage transaction layer. Match changes to
  the saved account and workspace, and keep quota watching read-only.
- Use test fixtures or an isolated Codex home for account writes. Keep
  credentials, saved user data, and live conversations out of the repo
  and artifacts.
- Follow [Contributing](CONTRIBUTING.md) for verification. Keep product and
  usage docs in sync with command or menu changes. Follow the
  [release checklist](docs/RELEASING.md) for packaging and platform checks.
