## What and why

## Verification

- [ ] `uv run pytest -q` passes (Python 3.12 and 3.14 if you can)
- [ ] `uv run python scripts/verify_python_package.py` passes
- [ ] Pool writes go through `pool.store.transaction` and are checked against the oracle in `compat/` (if touched)
- [ ] Docs updated for any command or menu change (README, docs/USAGE.md, docs/PRODUCT.md)

No tokens, `auth.json`, pool files or real account details in the diff, tests or logs.
