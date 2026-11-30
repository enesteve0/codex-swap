"""Golden outputs from Claude Swap 1.2.0's PURE menu bar functions, for Codex Swap's P8a tests
(tests/data/claude_swap_1.2.0_menubar.json; read by test_launch_agent.py and test_menubar.py).

Claude Swap is MIT-licensed (realiti4/claude-swap). Run with its own installed interpreter, isolated,
with a synthetic HOME that cannot be created and an empty work directory for the fixture files:

    WORK="$(mktemp -d)"; CLAUDE_SWAP_PY=~/.local/share/uv/tools/claude-swap/bin/python
    env -i HOME=/golden-home PATH=/usr/bin:/bin "$CLAUDE_SWAP_PY" -I
        tests/data/make_claude_swap_menubar_goldens.py "$WORK" tests/data/claude_swap_1.2.0_menubar.json

(one command; the second line continues the first).

Nothing here reaches `_launchctl`, `sfltool`, `ps`, the Keychain or the real home: only
`build_plist`, `_plist_dict`, `_path_env`, `program_arguments`, the path helpers with every argument
given, `_parse_etime`, `_btm_record_disallowed` on synthetic dumps, `MenuBarSettings.load` on
fixture files under WORK, `framework_build_warning` with every input given, and
`ensure_notification_identity` with an executable under WORK.
"""
from __future__ import annotations

import json
import os
import plistlib
import sys
from dataclasses import asdict
from pathlib import Path

assert os.environ.get("HOME") == "/golden-home", "run with HOME=/golden-home"

from claude_swap import launch_agent as la  # noqa: E402
from claude_swap import menubar as mb  # noqa: E402

work, out = Path(sys.argv[1]), Path(sys.argv[2])
home = Path("/golden-home")

PLIST_CASES = {
    "console-script": (["/golden-home/.local/bin/cswap"], {}),
    "forwarded-env": (["/golden-home/.local/bin/cswap"], {
        "https_proxy": "", "HTTPS_PROXY": "http://proxy.test:3128", "http_proxy": "http://user:pw@proxy.test:8080",
        "HTTP_PROXY": "", "no_proxy": "localhost,127.0.0.1", "NO_PROXY": "", "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "SSL_CERT_DIR": "", "CLAUDE_CONFIG_DIR": "/golden-home/profile-a", "CLAUDE_SECURESTORAGE_CONFIG_DIR": "",
        "XDG_DATA_HOME": "/golden-home/xdg", "ANTHROPIC_API_KEY": "unrelated-value", "PATH": "/not/forwarded",
        "HOME": "/elsewhere", "all_proxy": "socks5://not-forwarded"}),
    "interpreter-fallback": (["/opt/py/bin/python3.12", "-m", "claude_swap"], {}),
    "framework-fallback": (["/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12", "-m", "claude_swap"], {}),
    "markup-in-path": (["/golden-home/odd & <dir>/bin/cswap"], {"SSL_CERT_FILE": "/a&b/<c>.pem"}),
    "relative-program": (["cswap"], {}),
    "program-in-usr-local-bin": (["/usr/local/bin/cswap"], {}),
    "program-in-usr-bin": (["/usr/bin/cswap"], {}),
}

plists = {}
for name, (program, env) in PLIST_CASES.items():
    plists[name] = {
        "program": program,
        "env": env,
        "dict": la._plist_dict(program, la.LABEL, home, env),
        "xml": la.build_plist(program, la.LABEL, home, env).decode("utf-8"),
        "path_env": la._path_env(program),
        "program_arguments": la.program_arguments(program),
    }

paths = {
    "plist_path": str(la.plist_path(la.LABEL, home)),
    "session_plist_path": str(la.session_plist_path(la.LABEL, home / ".claude-swap-backup")),
    "worker_stamp_path": str(la.worker_stamp_path(home / ".claude-swap-backup")),
    "log_paths": [str(p) for p in la.log_paths(la.LABEL, home)],
    "service_target": la.service_target(la.LABEL, 501),
    "domain_target": la.domain_target(501),
}

ETIME = ["", "05", "00:05", "1:02:03", "2-03:04:05", "x-01:02", "01:02:03:04", " 12:34 \n", "1-2", "-01:02",
         "10-00:00:00", "59:59", "a:b", "1:2:3"]
etime = {text: la._parse_etime(text) for text in ETIME}


def record(n: int, identifier: str, disposition: str | None) -> str:
    lines = [f" #{n}:", "                 UUID: 00000000-0000-0000-0000-00000000000%d" % n,
             "                 Name: cswap", "                 Type: legacy agent (0x10008)"]
    if disposition is not None:
        lines.append(f"          Disposition: {disposition}")
    lines.append(f"           Identifier: {identifier}")
    lines.append("                  URL: file:///golden-home/Library/LaunchAgents/com.cswap.menubar.plist")
    return "\n".join(lines)


HEADER = ("========================\n Records for UID 501 : 00000000-0000-0000-0000-000000000000\n"
          "========================\n\n ServiceManagement migrated: true\n\n Items:\n\n")
DISALLOWED = "[enabled, disallowed, notified] (0xa)"
ALLOWED = "[enabled, allowed, notified] (0xb)"
BTM_CASES = {
    "ours-disallowed": HEADER + record(1, "8.com.cswap.menubar", DISALLOWED),
    "ours-allowed": HEADER + record(1, "8.com.cswap.menubar", ALLOWED),
    "other-disallowed-ours-allowed": HEADER + record(1, "8.com.other.agent", DISALLOWED) + "\n\n"
    + record(2, "8.com.cswap.menubar", ALLOWED),
    "ours-disallowed-then-another": HEADER + record(1, "8.com.cswap.menubar", DISALLOWED) + "\n\n"
    + record(2, "8.com.other.agent", ALLOWED),
    "bare-label-disallowed": HEADER + record(1, "com.cswap.menubar", DISALLOWED),
    "longer-identifier": HEADER + record(1, "8.com.cswap.menubar.extra", DISALLOWED),
    "suffix-without-dot": HEADER + record(1, "8xcom.cswap.menubar", DISALLOWED),
    "disposition-without-brackets": HEADER + record(1, "8.com.cswap.menubar", "disallowed"),
    "identifier-before-disposition": HEADER + "\n".join([
        " #1:", "           Identifier: 8.com.cswap.menubar", f"          Disposition: {DISALLOWED}"]),
    "empty": "",
    "allowed-then-ours-disallowed": HEADER + record(1, "8.com.cswap.menubar", ALLOWED) + "\n\n"
    + record(2, "8.com.cswap.menubar", DISALLOWED),
    "disallowed-flag-substring": HEADER + record(1, "8.com.cswap.menubar", "[enabled, notdisallowed] (0x1)"),
    "no-disposition": HEADER + record(1, "8.com.cswap.menubar", None),
    "disposition-of-previous-record": HEADER + "\n".join([
        " #1:", f"          Disposition: {DISALLOWED}", "           Identifier: 8.com.other.agent", " #2:",
        "           Identifier: 8.com.cswap.menubar"]),
}
btm = {name: {"dump": dump, "disallowed": la._btm_record_disallowed(dump, la.LABEL)} for name, dump in BTM_CASES.items()}

SETTINGS_CASES = {
    "missing": None,
    "empty-object": "{}",
    "all-set": json.dumps({"show_account_name": False, "title_pct": "5h", "refresh_interval": 300,
                           "auto_switch_enabled": True}),
    "wrong-types": json.dumps({"show_account_name": "no", "title_pct": 7, "refresh_interval": "60",
                               "auto_switch_enabled": 1}),
    "bool-for-int": json.dumps({"refresh_interval": True}),
    "float-for-int": json.dumps({"refresh_interval": 30.0}),
    "unknown-keys": json.dumps({"color": "red", "auto_switch_enabled": True}),
    "not-an-object": "[1, 2]",
    "corrupt": "{\"auto_switch_enabled\": tru",
    "null": "null",
    "unlisted-values-kept": json.dumps({"title_pct": "hourly", "refresh_interval": -5}),
}
settings_dir = work / "settings"
settings_dir.mkdir(parents=True, exist_ok=True)
menubar_settings = {}
for name, text in SETTINGS_CASES.items():
    path = settings_dir / f"{name}.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    loaded = asdict(mb.MenuBarSettings.load(path))
    menubar_settings[name] = {"text": text, "loaded": loaded}
saved_path = settings_dir / "saved" / "menubar_settings.json"
mb.MenuBarSettings(show_account_name=False, refresh_interval=30, auto_switch_enabled=True).save(saved_path)
menubar_settings_saved = {"text": saved_path.read_text(encoding="utf-8"), "mode": oct(saved_path.stat().st_mode & 0o777)}

framework = {}
for fw in ("", "Python"):
    for mac in ("26.0", "26", "25.9", "15.6", "27.1", "", "abc", "26.0.1"):
        for method in ("uv", "pipx", "other"):
            text = mb.framework_build_warning(framework=fw, install_method=method, mac_ver=mac)
            framework[f"{fw or 'none'}|{mac}|{method}"] = text

identity = {}
for name, existing in {
    "absent": None,
    "corrupt": b"not a plist",
    "complete": plistlib.dumps({"CFBundleIdentifier": "com.example.keep", "CFBundleName": "keep", "Other": 1}),
    "name-only": plistlib.dumps({"CFBundleName": "named"}),
    "id-only": plistlib.dumps({"CFBundleIdentifier": "com.example.id"}),
    "empty-values": plistlib.dumps({"CFBundleIdentifier": "", "CFBundleName": ""}),
    "not-a-dict": plistlib.dumps([1, 2]),
}.items():
    bindir = work / "identity" / name / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    target = bindir / "Info.plist"
    if existing is not None:
        target.write_bytes(existing)
    result = mb.ensure_notification_identity(bindir / "python", platform="darwin")
    identity[name] = {"existing": None if existing is None else existing.decode("utf-8", "replace"),
                      "returned": None if result is None else result.name,
                      "after": plistlib.loads(target.read_bytes()) if target.exists() else None}
off_mac = work / "identity" / "linux" / "bin"
off_mac.mkdir(parents=True, exist_ok=True)
identity_linux = {"returned": mb.ensure_notification_identity(off_mac / "python", platform="linux"),
                  "wrote": (off_mac / "Info.plist").exists()}

constants = {
    "LABEL": la.LABEL, "WORKER_FLAG": la.WORKER_FLAG, "SYSTEM_SETTINGS_HINT": la.SYSTEM_SETTINGS_HINT,
    "STAMP_NAME": la.STAMP_NAME, "_FORWARDED_ENV_KEYS": list(la._FORWARDED_ENV_KEYS),
    "_PROFILE_ENV_KEYS": list(la._PROFILE_ENV_KEYS), "_EXTRA_PATH_DIRS": list(la._EXTRA_PATH_DIRS),
    "_BASE_PATH_DIRS": list(la._BASE_PATH_DIRS), "_STAMP_GRACE_SECONDS": la._STAMP_GRACE_SECONDS,
    "_UNLOAD_TIMEOUT_SECONDS": la._UNLOAD_TIMEOUT_SECONDS, "_UNLOAD_POLL_SECONDS": la._UNLOAD_POLL_SECONDS,
    "_SPAWN_TIMEOUT_SECONDS": la._SPAWN_TIMEOUT_SECONDS, "_BTM_DUMP_TIMEOUT_SECONDS": la._BTM_DUMP_TIMEOUT_SECONDS,
    "MIN_AFFECTED_MACOS": mb.MIN_AFFECTED_MACOS, "REFRESH_CHOICES": list(mb.REFRESH_CHOICES),
    "TITLE_PCT_CHOICES": list(mb.TITLE_PCT_CHOICES), "MenuBarSettings": asdict(mb.MenuBarSettings()),
}

out.write_text(json.dumps({
    "source": "claude-swap 1.2.0 (realiti4/claude-swap, MIT): launch_agent.py and menubar.py pure functions",
    "generated_with": f"Python {sys.version.split()[0]}, HOME=/golden-home, every path argument given",
    "constants": constants, "plists": plists, "paths": paths, "etime": etime, "btm": btm,
    "menubar_settings": menubar_settings, "menubar_settings_saved": menubar_settings_saved,
    "framework_build_warning": framework, "notification_identity": identity,
    "notification_identity_off_macos": identity_linux,
}, indent=1, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
print(f"wrote {out}")
