"""Command-line colors (printer.py): on with FORCE_COLOR or a terminal, off with NO_COLOR or a pipe,
the palette from ui.theme, and JSON output always plain."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from codex_swap import printer, settings
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.cli import main
from codex_swap.local import LocalBackend
from codex_swap.model import key, ref
from codex_swap.pool import paths

DARK_ACCENT, LIGHT_ACCENT, RED = "\033[38;5;173m", "\033[38;2;149;76;42m", "\033[31m"


@pytest.fixture(autouse=True)
def fresh_printer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    yield
    printer.reset()


def write_pool() -> dict:
    account = {"accountId": "ws-a", "recordId": "rec-a", "email": "a@example.test", "refreshToken": "rt-a",
               "accessToken": "at-a", "expiresAt": 4102444800000, "addedAt": 1, "lastUsed": 0, "enabled": True}
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": [account], "activeIndex": 0}))
    return account


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), LocalBackend())
    out, err = capsys.readouterr()
    return code, out, err


def test_force_color_styles_list_and_no_color_wins(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    account = write_pool()
    AccountsMeta().set_field(key(ref(account)), "alias", "dev")
    assert "\033[" not in run(capsys, "list")[1], "a pipe gets plain text"
    monkeypatch.setenv("FORCE_COLOR", "1")
    out = run(capsys, "list")[1]
    assert f"{DARK_ACCENT}dev\033[0m (a@example.test)" in out and "\033[1m" in out
    monkeypatch.setenv("NO_COLOR", "")
    assert "\033[" not in run(capsys, "list")[1]


def test_the_palette_follows_ui_theme(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    monkeypatch.setenv("FORCE_COLOR", "1")
    settings.set_setting("ui.theme", "light")
    out = run(capsys, "list")[1]
    assert LIGHT_ACCENT in out and DARK_ACCENT not in out
    settings.set_setting("ui.theme", "auto")  # The command line does not ask the terminal: auto is dark.
    assert DARK_ACCENT in run(capsys, "list")[1]


def test_json_stays_plain_and_errors_are_red_only_on_the_human_path(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    monkeypatch.setenv("FORCE_COLOR", "1")
    for argv in (["list", "--json"], ["status", "--json"], ["switch", "1", "--json"], ["config", "--json"]):
        code, out, err = run(capsys, *argv)
        assert code == 0 and "\033[" not in out + err, argv
        json.loads(out)
    Path(paths.pool_path()).write_text("{broken")
    code, out, err = run(capsys, "list", "--json")
    assert code == 1 and "\033[" not in out + err and json.loads(out)["error"]["type"] == "BackendError"
    code, out, err = run(capsys, "list")
    assert (code, out) == (1, "") and err == f"{RED}Error: Saved account storage could not be validated.\033[0m\n"
