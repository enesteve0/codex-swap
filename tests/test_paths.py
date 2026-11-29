"""Pool directory resolution must pick the same directory as codex-multi-auth."""
from __future__ import annotations

from pathlib import Path

import pytest

import oracle
from codex_swap.pool import paths

ACCOUNTS = "openai-codex-accounts.json"


def _layout(home: Path, files: list[str]) -> None:
    for relative in files:
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith("/"):
            target.mkdir(exist_ok=True)
        else:
            target.write_text("{}")


SCENARIOS = {
    "env override wins": ({"CODEX_MULTI_AUTH_DIR": "{home}/custom"}, [f".codex/multi-auth/{ACCOUNTS}"]),
    "explicit non-default CODEX_HOME": ({"CODEX_HOME": "{home}/alt"}, [f".codex/multi-auth/{ACCOUNTS}"]),
    "default CODEX_HOME spelled with trailing slash": ({"CODEX_HOME": "{home}/.codex/"}, [f"DevTools/config/codex/multi-auth/{ACCOUNTS}"]),
    "nothing anywhere": ({}, []),
    "primary has accounts": ({}, [f".codex/multi-auth/{ACCOUNTS}"]),
    "only DevTools has accounts": ({}, [f"DevTools/config/codex/multi-auth/{ACCOUNTS}"]),
    "legacy ~/.codex has accounts": ({}, [f".codex/{ACCOUNTS}"]),
    "WAL alone counts": ({}, [f"DevTools/config/codex/multi-auth/{ACCOUNTS}.wal"]),
    "rotate and tmp files do not count": ({}, [f"DevTools/config/codex/multi-auth/{ACCOUNTS}.bak.rotate.x.tmp", "DevTools/config/codex/multi-auth/settings.json"]),
    "backup sibling counts": ({}, [f"DevTools/config/codex/multi-auth/{ACCOUNTS}.bak"]),
    "signals only in fallback": ({}, ["DevTools/config/codex/multi-auth/projects/"]),
    "signals in primary beat fallback signals": ({}, [".codex/multi-auth/config.json", "DevTools/config/codex/multi-auth/settings.json"]),
}


@oracle.requires_oracle
@pytest.mark.parametrize("name", SCENARIOS)
def test_matches_upstream(name: str, temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_template, files = SCENARIOS[name]
    _layout(temp_home, files)
    for variable in ("CODEX_HOME", "CODEX_MULTI_AUTH_DIR"):
        monkeypatch.delenv(variable, raising=False)
    overrides = {key: value.format(home=temp_home) for key, value in env_template.items()}
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    node_env = oracle.safe_env(temp_home)
    for variable in ("CODEX_HOME", "CODEX_MULTI_AUTH_DIR"):
        node_env.pop(variable)
    node_env.update(overrides)
    expected = oracle.call("paths", temp_home, env=node_env)
    assert paths.multi_auth_dir() == expected["multiAuthDir"]
    assert paths.codex_home() == expected["codexHome"]
    assert paths.pool_path() == expected["storagePath"]
