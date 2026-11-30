"""`codex-swap run` against a stand-in Codex binary and a fake router (Phase 2 launcher).

The stand-in records its arguments and selected environment, then exits as told. The fake
router records how it was started and stopped. Nothing here makes a network request.
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from codex_swap import data_paths, launcher, model, sessions
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.backend import BackendError
from codex_swap.mappings import MappingStore
from codex_swap.model import SelectionError
from codex_swap.pool import paths, store
from codex_swap.proxy import ProxyHandle

BASE_URL = "http://127.0.0.1:1234"
CLIENT_KEY = "fixture-client-key"
BASE = ["--no-daemon", "-c", f'openai_base_url="{BASE_URL}"', "-c", 'model_provider="openai"',
        "-c", 'cli_auth_credentials_store="file"']
LEGACY = launcher.LEGACY_PROVIDER
TABLE = f"model_providers.{LEGACY}"
OPENAI_THREAD = "019a0000-0000-7000-8000-000000000001"
LEGACY_THREAD = "019a0000-0000-7000-8000-000000000002"
FOREIGN_THREAD = "019a0000-0000-7000-8000-000000000003"
UNNAMED_THREAD = "019a0000-0000-7000-8000-000000000004"
MISSING_THREAD = "019a0000-0000-7000-8000-000000000005"
SCRUBBED = ("OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "NODE_OPTIONS", "CODEX_SWAP_LAUNCH",
            "CODEX_MULTI_AUTH_BYPASS", "CODEX_MULTI_AUTH_FORCE_ACCOUNT", "CODEX_MULTI_AUTH_FORCE_ACCOUNT_INDEX",
            "CODEX_MULTI_AUTH_RUNTIME_PROXY_UPSTREAM_BASE_URL", "CODEX_SWAP_SESSION")

STUB = f"""
import json, os, signal, sys, time
record = os.environ["CODEX_SWAP_TEST_RECORD"]
entry = os.path.join(os.environ.get("CODEX_SWAP_TEST_SESSIONS", ""), os.environ.get("CODEX_SWAP_TEST_LAUNCHER", "") + ".json")
with open(record, "w") as handle:
    json.dump({{
        "session": json.load(open(entry)) if os.path.exists(entry) else None,
        "argv": sys.argv[1:],
        "env": {{name: os.environ.get(name) for name in ("OPENAI_API_KEY", "NO_PROXY", "no_proxy", "CODEX_SWAP_TEST_KEEP",
                                                       "CODEX_SWAP_SESSION")}},
        "scrubbed": sorted(name for name in os.environ if name.upper() in {SCRUBBED!r}),
        "sigint": "ignored" if signal.getsignal(signal.SIGINT) == signal.SIG_IGN else "default",
    }}, handle)
action = os.environ.get("CODEX_SWAP_TEST_ACTION")
if action == "wait":
    open(record + ".ready", "w").close()
    deadline = time.monotonic() + 10
    while not os.path.exists(record + ".release") and time.monotonic() < deadline:
        time.sleep(0.02)
elif action == "kill":
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(int(os.environ.get("CODEX_SWAP_TEST_EXIT", "0")))
"""


class Router:
    """Stands in for start_proxy: records each start and stop."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.stops = 0

    def __call__(self, **kwargs: object) -> ProxyHandle:
        self.calls.append(kwargs)
        return ProxyHandle(base_url=BASE_URL, client_key=CLIENT_KEY, _stop=self._stop)

    def _stop(self) -> None:
        self.stops += 1


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def write_pool(*enabled: bool) -> None:
    accounts = [{"accountId": f"fixture-workspace-{i}", "email": "test@example.test",
                 "accessToken": f"fixture-access-{i}", "refreshToken": f"fixture-refresh-{i}",
                 "expiresAt": 4102444800000, "addedAt": 1 + i, "lastUsed": 0, "enabled": on}
                for i, on in enumerate(enabled)]
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0}))


def write_auth(content: object) -> None:
    text = content if isinstance(content, str) else json.dumps(content)
    (Path(paths.codex_home()) / "auth.json").write_text(text)


def catalog(directory: Path, threads: dict[str, str | None], journal: str = "delete") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA journal_mode={journal}")
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT)")
        db.executemany("INSERT INTO threads VALUES (?, ?)", threads.items())
        db.commit()
    return path


@pytest.fixture(autouse=True)
def isolated_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own catalog or binary override must not leak into these tests."""
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.delenv("CODEX_SWAP_REAL_CODEX_BIN", raising=False)


@pytest.fixture
def router() -> Router:
    return Router()


@pytest.fixture
def ready(temp_home: Path) -> None:
    """An enabled account and a file-backed ChatGPT login."""
    write_pool(True)
    write_auth({"auth_mode": "chatgpt", "tokens": {"access_token": "fixture-native-access"}})


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The stand-in Codex, selected through CODEX_SWAP_REAL_CODEX_BIN. Returns its record path."""
    directory = tmp_path / "bin"
    directory.mkdir()
    record = tmp_path / "record.json"
    monkeypatch.setenv("CODEX_SWAP_TEST_RECORD", str(record))
    monkeypatch.setenv("CODEX_SWAP_TEST_SESSIONS", str(data_paths.sessions_dir()))
    # The launcher is this process. Not the stub's parent pid: on Windows a venv's python.exe is a
    # redirector that starts the real interpreter as its child.
    monkeypatch.setenv("CODEX_SWAP_TEST_LAUNCHER", str(os.getpid()))
    if sys.platform == "win32":
        # Windows can't execute a script without a shell, so take the npm package path:
        # a codex.js entry run by "node", which here is this Python.
        entry = directory / "codex.js"
        entry.write_text(STUB)
        monkeypatch.setenv("CODEX_SWAP_REAL_CODEX_BIN", str(entry))
        node = functools.partial(launcher.codex_command, which=lambda name: sys.executable if name == "node" else None)
        monkeypatch.setattr(launcher, "codex_command", node)
    else:
        script = directory / "codex_stub.py"
        script.write_text(STUB)
        codex = directory / "codex"
        codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        codex.chmod(0o755)
        monkeypatch.setenv("CODEX_SWAP_REAL_CODEX_BIN", str(codex))
    return record


def recorded(record: Path) -> dict:
    return json.loads(record.read_text())


def session_entries() -> list[str]:
    directory = data_paths.sessions_dir()
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def launch(router: Router, args: list[str], terminal: tuple[str, ...] = ("stdin", "stdout"),
           account: str | None = None) -> int:
    """Run the launcher with the named streams reporting a terminal.

    Patched around the call, not in a fixture, because pytest's capture re-installs
    sys.stdin and sys.stdout at the start of each test phase.
    """
    with contextlib.ExitStack() as stack:
        for name in terminal:
            stack.enter_context(mock.patch.object(sys, name, Terminal()))
        return launcher.launch(args, account=account, start=router)


def refused(router: Router, args: list[str], terminal: tuple[str, ...] = ("stdin", "stdout"),
            account: str | None = None, error_type: type[Exception] = BackendError) -> str:
    with pytest.raises(error_type) as error:
        launch(router, args, terminal, account)
    assert router.calls == [], "nothing starts when the launch is refused"
    return str(error.value)


# Launch shape and environment


def test_plain_run_routes_codex_through_the_router(ready, stub: Path, router: Router,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "corp.example")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-user-api-key")
    for name in SCRUBBED:
        monkeypatch.setenv(name, "fixture-inherited")
    monkeypatch.setenv("CODEX_SWAP_TEST_KEEP", "kept")

    assert launch(router, []) == 0
    seen = recorded(stub)
    assert seen["argv"] == BASE
    assert seen["env"]["OPENAI_API_KEY"] == CLIENT_KEY, "Codex presents the router's client key"
    assert seen["env"]["NO_PROXY"] == "corp.example,localhost,127.0.0.1,::1"
    if sys.platform != "win32":
        assert seen["env"]["no_proxy"] == "localhost,127.0.0.1,::1"
    assert seen["scrubbed"] == [], "inherited credentials and overrides never reach Codex"
    assert seen["env"]["CODEX_SWAP_TEST_KEEP"] == "kept"
    assert router.calls == [{"codex_home": paths.codex_home(), "pool_path": paths.pool_path(), "session_account": None}]
    assert router.stops == 1


def test_the_session_is_registered_while_codex_runs_and_removed_after(ready, stub: Path, router: Router) -> None:
    assert launch(router, []) == 0
    session = recorded(stub)["session"]
    assert session is not None, "the entry exists before Codex starts"
    assert session["pid"] == os.getpid() and session["cwd"] == os.getcwd() and session["account"] is None
    assert abs(session["startedAt"] - time.time()) < 60
    assert session_entries() == []


def test_a_refused_launch_registers_nothing(ready, stub: Path, router: Router) -> None:
    assert launch(router, ["exec", "hi"]) == 2
    assert session_entries() == [] and not data_paths.data_root().exists()


def test_a_router_that_fails_to_start_leaves_no_session(ready, stub: Path) -> None:
    def broken(**kwargs: object) -> ProxyHandle:
        raise OSError("fixture: no port")

    with pytest.raises(OSError):
        launch(broken, [])  # type: ignore[arg-type]
    assert session_entries() == []


def test_an_unwritable_registry_does_not_stop_codex(ready, stub: Path, router: Router, caplog) -> None:
    data_paths.data_root().parent.mkdir(parents=True, exist_ok=True)
    data_paths.data_root().write_text("not a directory")
    with caplog.at_level("WARNING", logger="codex-swap"):
        assert launch(router, []) == 0
    assert recorded(stub)["session"] is None and "Could not record the session" in caplog.text


@pytest.mark.parametrize("args", [
    ["resume", "--all"],
    ["resume", OPENAI_THREAD],
    ["fork", OPENAI_THREAD],
    ["resume", "--last"],
    ["-c", 'model="gpt-5"', "-m", "gpt-5", "resume", OPENAI_THREAD],
    ["--config=model=x", "-s", "read-only", "fork", OPENAI_THREAD],
    ["-i", "a.png", "b.png", "--", "fix the build"],
    ["-m", "exec"],
    ["-i", "a.png", "exec"],
    ["--", "exec"],
    ["hello"],
], ids=lambda args: " ".join(args))
def test_sessions_pass_through_unchanged(ready, stub: Path, router: Router, args: list[str]) -> None:
    assert launch(router, args) == 0
    assert recorded(stub)["argv"] == BASE + args
    assert router.stops == 1


def test_codex_env_scrubs_case_insensitively() -> None:
    base = {"openai_api_key": "x", "Node_Options": "--require=x", "codex_multi_auth_force_account_index": "1",
            "OPENAI_BASE_URL": "https://example.invalid", "CODEX_MULTI_AUTH_DIR": "/kept", "PATH": "/bin"}
    env = launcher.codex_env(base, CLIENT_KEY)
    assert env["OPENAI_API_KEY"] == CLIENT_KEY and env["CODEX_MULTI_AUTH_DIR"] == "/kept" and env["PATH"] == "/bin"
    assert not {"openai_api_key", "Node_Options", "codex_multi_auth_force_account_index", "OPENAI_BASE_URL"} & set(env)
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    if sys.platform != "win32":
        assert env["no_proxy"] == "localhost,127.0.0.1,::1"


# Session accounts (`run [NUM|EMAIL|ALIAS]`) and directory mappings


def accounts_pool(*rows: dict) -> list[dict]:
    """Saved accounts a, b, c (or `rows`), with stored record ids."""
    rows = rows or tuple({"accountId": f"ws-{name}", "recordId": f"record-{name}", "email": f"{name}@example.test",
                          "accessToken": f"access-{name}", "refreshToken": f"refresh-{name}",
                          "expiresAt": 4102444800000, "addedAt": 1, "lastUsed": 0, "enabled": True} for name in "abc")
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": list(rows), "activeIndex": 0}))
    return list(rows)


def identity(row: dict) -> str:
    return model.identity(row)


def plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.mark.parametrize("selector", ["2", "b@example.test", "B@Example.test", "dev"])
def test_a_named_account_is_this_sessions_own(ready, stub: Path, router: Router, capsys, selector: str) -> None:
    rows = accounts_pool()
    AccountsMeta().set_field(identity(rows[1]), "alias", "dev")
    assert launch(router, ["resume", "--all"], account=selector) == 0
    seen = recorded(stub)
    assert router.calls == [{"codex_home": paths.codex_home(), "pool_path": paths.pool_path(),
                             "session_account": identity(rows[1])}], "the router's forced pin, by identity"
    assert seen["session"]["account"] == identity(rows[1]), "the registry names the session account"
    assert seen["env"]["CODEX_SWAP_SESSION"] == str(os.getpid()), "the guard variable names the launcher"
    assert seen["argv"] == BASE + ["resume", "--all"]
    out, err = capsys.readouterr()
    assert out == ""
    assert plain(err) == "Launching Account-2 (b@example.test) [session mode]\n", "notices go to stderr"
    assert session_entries() == []


def test_a_run_that_follows_the_pool_drops_an_inherited_guard_variable(ready, stub: Path, router: Router,
                                                                      capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    accounts_pool()
    monkeypatch.setenv("CODEX_SWAP_SESSION", "4242")  # started inside another session's shell
    assert launch(router, []) == 0
    seen = recorded(stub)
    assert seen["env"]["CODEX_SWAP_SESSION"] is None and seen["scrubbed"] == []
    assert seen["session"]["account"] is None
    assert router.calls[0]["session_account"] is None
    assert plain(capsys.readouterr().err) == f"No account mapped for {os.getcwd()} — launching the default account.\n"


def test_the_nearest_mapped_directory_names_the_session_account(ready, stub: Path, router: Router, capsys,
                                                               tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = accounts_pool()
    work = tmp_path / "work"
    deep = work / "client" / "app" / "src"
    deep.mkdir(parents=True)
    MappingStore().set(work, identity(rows[0]), "a@example.test")
    MappingStore().set(work / "client", identity(rows[2]), "c@example.test")
    monkeypatch.chdir(deep)
    assert launch(router, []) == 0
    assert router.calls[0]["session_account"] == identity(rows[2]), "the deepest mapping wins"
    assert recorded(stub)["session"]["account"] == identity(rows[2])
    assert plain(capsys.readouterr().err) == "Launching Account-3 (c@example.test) [session mode]\n"
    # A named account beats the mapping.
    assert launch(router, [], account="1") == 0
    assert router.calls[1]["session_account"] == identity(rows[0])


def test_a_mapping_follows_its_account_to_another_slot(ready, stub: Path, router: Router, capsys,
                                                       tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = accounts_pool()
    MappingStore().set(tmp_path, identity(rows[2]), "c@example.test")
    accounts_pool(rows[2], rows[0], rows[1])  # c is slot 1 now
    monkeypatch.chdir(tmp_path)
    assert launch(router, []) == 0
    assert router.calls[0]["session_account"] == identity(rows[2])
    assert plain(capsys.readouterr().err) == "Launching Account-1 (c@example.test) [session mode]\n"


def test_a_mapping_whose_account_left_launches_the_default_account(ready, stub: Path, router: Router, capsys,
                                                                   tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = accounts_pool()
    MappingStore().set(tmp_path, '["record-gone", "ws-gone"]', "gone@example.test")
    monkeypatch.chdir(tmp_path)
    assert launch(router, []) == 0
    assert router.calls[0]["session_account"] is None and recorded(stub)["session"]["account"] is None
    assert recorded(stub)["env"]["CODEX_SWAP_SESSION"] is None
    assert plain(capsys.readouterr().err) == "Mapped account gone@example.test no longer exists — launching the default account.\n"
    assert rows


@pytest.mark.parametrize(("selector", "message"), [
    ("9", "Account-9 does not exist"),
    ("nobody@example.test", "No account found with identifier: nobody@example.test"),
    ("resume", "No account found with identifier: resume"),
    ("test@example.test", "Email 'test@example.test' is ambiguous — matches accounts: 1 [Workspace …kspace-0], "
                          "2 [Workspace …kspace-1]. Use account number instead (e.g., coswap switch 1)."),
])
def test_an_account_that_does_not_resolve_is_refused_without_a_prompt(ready, stub: Path, router: Router,
                                                                       selector: str, message: str) -> None:
    write_pool(True, True)
    assert refused(router, [], account=selector, error_type=SelectionError) == message
    assert not stub.exists() and session_entries() == []


def test_a_disabled_account_is_refused_at_launch(ready, stub: Path, router: Router, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    rows = accounts_pool()
    rows[1]["enabled"] = False
    accounts_pool(*rows)
    expected = ("Account-2 (b@example.test) is disabled, so the router would refuse every request in this session. "
                "Enable it with coswap enable 2, or run another account.")
    assert refused(router, [], account="2") == expected
    MappingStore().set(tmp_path, identity(rows[1]), "b@example.test")
    monkeypatch.chdir(tmp_path)
    assert refused(router, []) == expected, "a mapped account is held to the same rule"
    assert not stub.exists() and session_entries() == []


def test_a_running_sessions_account_is_skipped_by_a_live_auto_switch_tick(ready, stub: Path, router: Router,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end: the registry entry the real launcher writes, while the stand-in Codex waits, is what the
    engine's skip-live-session reads. As in Claude Swap, only a live tick consults it (when it freshens
    its target); a dry run stops at the decision. The skip is silent: the tick moves on to the next
    candidate."""
    from autoswitch_fixtures import Harness, pinned_name, seed, stop_all_engines
    from autoswitch_fixtures import write_pool as write_engine_pool
    # A live tick writes the pool: on the fixture home only.
    assert Path(paths.pool_path()).resolve().is_relative_to(Path(os.environ["HOME"]).resolve())
    assert data_paths.data_root().resolve().is_relative_to(Path(os.environ["HOME"]).resolve())
    write_engine_pool("abc", pinnedAccountIndex=0)
    monkeypatch.setenv("CODEX_SWAP_TEST_ACTION", "wait")
    started, release = Path(f"{stub}.ready"), Path(f"{stub}.release")
    found: dict[str, object] = {}

    def tick_while_codex_runs() -> None:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            found["registered"] = sessions.live_pids_for(model.identity(store.read_pool()["accounts"][1]))
            dry = Harness(dry_run=True)
            dry.source._live_sessions = sessions.live_sessions
            seed(dry.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
            dry.tick()
            found["dry"] = [(event.to_ref.get("number"), event.dry_run) for event in dry.switches()]
            live = Harness(clock=dry.clock)
            live.source._live_sessions = sessions.live_sessions
            live.tick()
            found["live"] = [(event.to_ref.get("number"), event.dry_run) for event in live.switches()]
            found["freshened"] = list(live.freshened)
            found["pinned"] = pinned_name()
        finally:
            release.touch()

    helper = threading.Thread(target=tick_while_codex_runs)
    helper.start()
    try:
        assert launch(router, [], account="b@example.test") == 0
    finally:
        release.touch()
        helper.join()
        stop_all_engines()
    assert found["registered"] == [os.getpid()]
    assert found["dry"] == [(2, True)], "a dry run decides on b and never looks at sessions"
    assert found["live"] == [(3, False)] and found["freshened"] == ["c"], "b, the session's account, is skipped"
    assert found["pinned"] == "c"
    assert session_entries() == []


def test_codex_env_sets_the_guard_variable_only_for_a_session_account() -> None:
    inherited = {"codex_swap_session": "1", "PATH": "/bin"}
    assert "codex_swap_session" not in launcher.codex_env(inherited, CLIENT_KEY)
    assert "CODEX_SWAP_SESSION" not in launcher.codex_env(inherited, CLIENT_KEY)
    env = launcher.codex_env(inherited, CLIENT_KEY, 4321)
    assert env["CODEX_SWAP_SESSION"] == "4321" and "codex_swap_session" not in env


# Argument guard


@pytest.mark.parametrize("args", [
    ["exec", "hi"], ["e", "hi"], ["login"], ["-c", "x=1", "app-server"], ["hello", "exec"], ["agents"],
    ["--oss"], ["--local-provider=ollama"], ["--remote", "ws://127.0.0.1:1"], ["--remote-auth-token-env=T"],
    ["resume", "--remote", "ws://127.0.0.1:1"], ["--account", "2"], ["--account=2"],
], ids=lambda args: " ".join(args))
def test_guard_refuses_other_commands(ready, stub: Path, router: Router, capsys, args: list[str]) -> None:
    assert launch(router, args) == 2
    assert capsys.readouterr().err == launcher.GUARD + "\n"
    assert router.calls == [] and not stub.exists(), "neither the router nor Codex starts"


@pytest.mark.parametrize(("args", "ok"), [
    ([], True), (["resume"], True), (["fork", "--last"], True), (["-C", "exec", "resume"], True),
    (["-p", "work", "-a", "never", "-o", "out.txt", "--color", "never", "resume"], True),
    (["--image", "a.png", "-", "review"], True), (["", "resume"], True), (["--", "--oss"], True),
    (["a", "x"], False), (["-p", "work", "review"], False), (["--image", "a.png", "-c", "k=v", "review"], False),
    (["-", "mcp"], False), (["fork", "--oss=1"], False), (["-m", "--oss"], True),
])
def test_guard_follows_codex_option_values(args: list[str], ok: bool) -> None:
    assert launcher.allowed(args) is ok


# Resume provider lookup


def test_resume_of_an_openai_thread_launches_normally(ready, stub: Path, router: Router, temp_home: Path) -> None:
    db = catalog(temp_home / ".codex", {OPENAI_THREAD: "openai", UNNAMED_THREAD: None, FOREIGN_THREAD: "ollama"})
    before = db.read_bytes()
    for args in (["resume", OPENAI_THREAD], ["fork", UNNAMED_THREAD], ["resume", MISSING_THREAD],
                 ["resume", "--last", FOREIGN_THREAD]):
        assert launch(router, args) == 0
        assert recorded(stub)["argv"] == BASE + args
    assert router.stops == 4
    assert db.read_bytes() == before, "the catalog is read-only"
    assert sorted(p.name for p in db.parent.glob("state_5.sqlite*")) == ["state_5.sqlite"]


def test_resume_of_a_router_thread_uses_the_legacy_provider(ready, stub: Path, router: Router, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path / "sqlite"))
    catalog(tmp_path / "sqlite", {LEGACY_THREAD: LEGACY})
    assert launch(router, ["resume", LEGACY_THREAD]) == 0
    argv = recorded(stub)["argv"]
    assert argv == ["--no-daemon", "-c", f'openai_base_url="{BASE_URL}"', "-c", f'model_provider="{LEGACY}"',
                    "-c", 'cli_auth_credentials_store="file"',
                    "-c", f'{TABLE}.name="codex-multi-auth"', "-c", f'{TABLE}.base_url="{BASE_URL}"',
                    "-c", f'{TABLE}.env_key="OPENAI_API_KEY"', "-c", f"{TABLE}.requires_openai_auth=false",
                    "-c", f'{TABLE}.http_headers.x-openai-actor-authorization="codex-multi-auth-local"',
                    "-c", f'{TABLE}.wire_api="responses"', "resume", LEGACY_THREAD]
    assert sum(arg.startswith("model_provider=") for arg in argv) == 1
    assert router.stops == 1


@pytest.mark.parametrize("args", [
    ["resume", FOREIGN_THREAD], ["-m", "gpt-5", "fork", FOREIGN_THREAD], ["resume", "--", FOREIGN_THREAD],
], ids=lambda args: " ".join(args))
def test_resume_of_a_foreign_thread_is_refused(ready, stub: Path, router: Router, temp_home: Path,
                                               args: list[str]) -> None:
    catalog(temp_home / ".codex", {FOREIGN_THREAD: "ollama"})
    assert refused(router, args) == launcher.FOREIGN_PROVIDER
    assert not stub.exists()


def test_resume_lookup_only_reads_explicit_thread_ids(temp_home: Path) -> None:
    catalog(temp_home / ".codex", {FOREIGN_THREAD: "ollama", "not-a-thread": "ollama"})
    assert launcher.resume_provider(["resume", "--last", FOREIGN_THREAD]) == "openai"
    assert launcher.resume_provider(["resume", "not-a-thread"]) == "openai"
    assert launcher.resume_provider(["--", "resume", FOREIGN_THREAD]) == "openai", "prompt text, not a command"
    assert launcher.resume_provider([FOREIGN_THREAD]) == "openai"
    with pytest.raises(BackendError):
        launcher.resume_provider(["fork", FOREIGN_THREAD])


def test_resume_lookup_reads_a_wal_catalog(temp_home: Path) -> None:
    """Codex keeps its catalog in WAL mode: readable while Codex writes, and after it closes."""
    db = catalog(temp_home / ".codex", {LEGACY_THREAD: LEGACY}, journal="wal")
    with contextlib.closing(sqlite3.connect(db)) as writer:
        writer.execute("INSERT INTO threads VALUES (?, ?)", (FOREIGN_THREAD, "ollama"))
        writer.commit()  # Lives in the -wal file until a checkpoint.
        assert launcher.resume_provider(["resume", LEGACY_THREAD]) == LEGACY
        with pytest.raises(BackendError, match=re.escape(launcher.FOREIGN_PROVIDER)):
            launcher.resume_provider(["resume", FOREIGN_THREAD])
    assert launcher.resume_provider(["fork", LEGACY_THREAD]) == LEGACY


def test_resume_without_a_catalog_launches_normally(temp_home: Path) -> None:
    assert not (temp_home / ".codex" / "state_5.sqlite").exists()
    assert launcher.resume_provider(["resume", FOREIGN_THREAD]) == "openai"


def test_unreadable_catalog_is_refused(ready, stub: Path, router: Router, temp_home: Path) -> None:
    (temp_home / ".codex" / "state_5.sqlite").write_text("not a database")
    assert refused(router, ["resume", FOREIGN_THREAD]) == launcher.INDEX_UNREADABLE


# Preconditions


@pytest.mark.parametrize("terminal", [(), ("stdin",), ("stdout",)])
def test_requires_an_interactive_terminal(ready, stub: Path, router: Router, terminal: tuple[str, ...]) -> None:
    assert refused(router, [], terminal) == "Managed Codex requires an interactive terminal."


def test_requires_an_enabled_account(ready, stub: Path, router: Router) -> None:
    write_pool(False, False)
    assert refused(router, []) == "Add or enable a Codex account first."
    write_pool()
    assert refused(router, []) == "Add or enable a Codex account first."
    os.remove(paths.pool_path())
    assert refused(router, []) == "Add or enable a Codex account first."
    Path(paths.pool_path()).write_text("{not json")
    assert refused(router, []) == "Saved account storage could not be validated."
    write_pool(False, True)
    assert launch(router, []) == 0


@pytest.mark.parametrize("auth", [
    None, "not json", "[]", '"chatgpt"', {"auth_mode": "apikey", "tokens": {"access_token": "x"}},
    {"auth_mode": "chatgpt"}, {"auth_mode": "chatgpt", "tokens": "x"}, {"auth_mode": "chatgpt", "tokens": []},
    {"auth_mode": "chatgpt", "tokens": {"access_token": ""}},
])
def test_requires_a_file_backed_chatgpt_login(ready, stub: Path, router: Router, auth: object) -> None:
    if auth is None:
        os.remove(Path(paths.codex_home()) / "auth.json")
    else:
        write_auth(auth)
    assert refused(router, []) == launcher.NEEDS_LOGIN
    assert not stub.exists()


def test_missing_codex_is_refused_before_the_router_starts(ready, router: Router, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SWAP_REAL_CODEX_BIN", str(tmp_path / "missing" / "codex"))
    assert refused(router, []) == launcher.BAD_OVERRIDE
    monkeypatch.delenv("CODEX_SWAP_REAL_CODEX_BIN")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert refused(router, []) == launcher.NOT_FOUND


# Exit codes, router shutdown and signals


def test_exit_code_passes_through(ready, stub: Path, router: Router, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SWAP_TEST_EXIT", "7")
    assert launch(router, []) == 7
    assert router.stops == 1
    assert recorded(stub)["session"] is not None and session_entries() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_signal_death_reports_128_plus_the_signal(ready, stub: Path, router: Router,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SWAP_TEST_ACTION", "kill")
    assert launch(router, []) == 128 + signal.SIGTERM
    assert router.stops == 1
    assert recorded(stub)["session"] is not None and session_entries() == []


def test_router_stops_when_codex_cannot_start(ready, stub: Path, router: Router,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGINT)

    def fail(*args: object, **kwargs: object) -> None:
        raise PermissionError("fixture")

    monkeypatch.setattr(launcher.subprocess, "Popen", fail)
    with pytest.raises(BackendError, match=re.escape(launcher.NOT_STARTED)):
        launch(router, [])
    assert router.stops == 1 and signal.getsignal(signal.SIGINT) is before
    assert session_entries() == []


def test_router_stops_when_waiting_fails(ready, stub: Path, router: Router, monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGINT)

    class Child:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def wait(self) -> int:
            raise RuntimeError("fixture")

    monkeypatch.setattr(launcher.subprocess, "Popen", Child)
    with pytest.raises(RuntimeError):
        launch(router, [])
    assert router.stops == 1 and signal.getsignal(signal.SIGINT) is before
    assert session_entries() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_ctrl_c_leaves_the_parent_routing_until_codex_exits(ready, stub: Path, router: Router,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SWAP_TEST_ACTION", "wait")
    monkeypatch.setenv("CODEX_SWAP_TEST_EXIT", "5")
    started, release = Path(f"{stub}.ready"), Path(f"{stub}.release")
    before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP)}
    during: dict[int, object] = {}

    def interrupt() -> None:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if started.exists():  # Codex is running, so the parent's handlers are in place.
            during.update({number: signal.getsignal(number) for number in before})
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)
        release.touch()

    helper = threading.Thread(target=interrupt)
    helper.start()
    try:
        code = launch(router, [])
    finally:
        release.touch()
        helper.join()
    assert code == 5 and router.stops == 1
    assert recorded(stub)["session"] is not None and session_entries() == []
    assert callable(during[signal.SIGINT]) and during[signal.SIGINT] is not signal.default_int_handler
    assert callable(during[signal.SIGQUIT]), "Ctrl-\\ doesn't kill the parent either"
    assert during[signal.SIGTSTP] == before[signal.SIGTSTP], "job control still stops the whole job"
    assert recorded(stub)["sigint"] == "default", "Codex itself still gets Ctrl-C"
    assert {number: signal.getsignal(number) for number in before} == before


# Binary resolution (fake paths, so the Windows rules run on every platform)


NODE = "C:\\Program Files\\nodejs\\node.exe"
ENTRY = "C:\\npm\\node_modules\\@openai\\codex\\bin\\codex.js"


def resolve(env: dict[str, str], *, windows: bool, found: str | None = None,
            files: set[str] | frozenset[str] = frozenset(),
            node: str | None = NODE) -> list[str]:
    def which(name: str) -> str | None:
        return node if name == "node" else found

    return launcher.codex_command(env, windows=windows, exists=files.__contains__, which=which)


@pytest.mark.parametrize("shim", ["C:\\npm\\codex.cmd", "C:\\npm\\codex.CMD", "C:\\npm\\codex.ps1",
                                  "C:\\npm\\codex.bat", "C:\\npm\\codex"])
def test_windows_npm_shims_run_the_package_entry(shim: str) -> None:
    assert resolve({}, windows=True, found=shim, files={shim, ENTRY}) == [NODE, ENTRY]
    assert resolve({"CODEX_SWAP_REAL_CODEX_BIN": shim}, windows=True, files={shim, ENTRY}) == [NODE, ENTRY]
    with pytest.raises(BackendError, match=re.escape(launcher.NOT_FOUND)):
        resolve({}, windows=True, found=shim, files={shim})
    with pytest.raises(BackendError, match=re.escape(launcher.BAD_OVERRIDE)):
        resolve({"CODEX_SWAP_REAL_CODEX_BIN": shim}, windows=True, files={shim})
    with pytest.raises(BackendError, match=re.escape(launcher.NO_NODE)):
        resolve({}, windows=True, found=shim, files={shim, ENTRY}, node=None)


def test_windows_resolution_rules() -> None:
    native = "C:\\tools\\codex.exe"
    assert resolve({}, windows=True, found=native, files={native}) == [native]
    unc = "\\\\server\\share\\codex.exe"
    assert resolve({"CODEX_SWAP_REAL_CODEX_BIN": f"  {unc} "}, windows=True, files={unc}) == [unc]
    for loose in ("\\bin\\codex.exe", "codex.exe", "C:codex.exe"):
        with pytest.raises(BackendError, match=re.escape(launcher.BAD_OVERRIDE)):
            resolve({"CODEX_SWAP_REAL_CODEX_BIN": loose}, windows=True, files={loose})
    with pytest.raises(BackendError, match=re.escape(launcher.NOT_FOUND)):
        resolve({}, windows=True)


def test_posix_resolution_rules() -> None:
    assert resolve({}, windows=False, found="/usr/local/bin/codex") == ["/usr/local/bin/codex"]
    assert resolve({"CODEX_SWAP_REAL_CODEX_BIN": "/opt/codex"}, windows=False, files={"/opt/codex"}) == ["/opt/codex"]
    entry = "/opt/node_modules/@openai/codex/bin/codex.js"
    assert resolve({"CODEX_SWAP_REAL_CODEX_BIN": entry}, windows=False, files={entry}, node="/usr/bin/node") == \
        ["/usr/bin/node", entry]
    with pytest.raises(BackendError, match=re.escape(launcher.NO_NODE)):
        resolve({"CODEX_SWAP_REAL_CODEX_BIN": entry}, windows=False, files={entry}, node=None)
    for bad in ("bin/codex", "/opt/missing"):
        with pytest.raises(BackendError, match=re.escape(launcher.BAD_OVERRIDE)):
            resolve({"CODEX_SWAP_REAL_CODEX_BIN": bad}, windows=False, files={"bin/codex"})
    with pytest.raises(BackendError, match=re.escape(launcher.NOT_FOUND)):
        resolve({}, windows=False)


@pytest.mark.parametrize("args", [["-c", "openai_base_url=http://elsewhere"], ["-c=model_provider=oss"],
                                  ["--config", "model_providers.x.base_url=http://y"], ["-ccli_auth_credentials_store=keyring"],
                                  ["--config=openai_base_url=http://z", "resume", "--all"]])
def test_router_settings_cannot_be_overridden(ready, router: Router, args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    from codex_swap.launcher import ROUTER_OVERRIDE
    assert launch(router, args) == 2
    assert ROUTER_OVERRIDE in capsys.readouterr().err
    assert router.calls == []


@pytest.mark.parametrize("args", [["-c", "model=gpt-x"], ["--", "-c", "openai_base_url=just prompt text"]])
def test_other_config_options_pass(args: list[str]) -> None:
    from codex_swap.launcher import overrides_router
    assert not overrides_router(args)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_to_the_launcher_reaches_codex(ready, stub: Path, router: Router, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_SWAP_TEST_ACTION", "wait")
    started, release = Path(f"{stub}.ready"), Path(f"{stub}.release")
    before = signal.getsignal(signal.SIGTERM)

    def terminate() -> None:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if started.exists():
            os.kill(os.getpid(), signal.SIGTERM)

    helper = threading.Thread(target=terminate)
    helper.start()
    try:
        code = launch(router, [])
    finally:
        release.touch()
        helper.join()
    assert code == 128 + signal.SIGTERM, "Codex was stopped by the forwarded SIGTERM"
    assert router.stops == 1 and signal.getsignal(signal.SIGTERM) is before
    assert recorded(stub)["session"] is not None and session_entries() == []
