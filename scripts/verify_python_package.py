"""Build the Python package, check its contents, install it privately and run the command.

Usage: uv run python scripts/verify_python_package.py
Everything happens in a temporary directory with its own HOME, so no real account data is read.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WHEEL_ALLOWED = re.compile(r"^(codex_swap/[\w/]+\.(py|tcss)|codex_swap_tui-[^/]+\.dist-info/(METADATA|WHEEL|RECORD|entry_points\.txt|licenses/(LICENSE|NOTICE\.md)))$")
SDIST_FORBIDDEN = re.compile(r"(^|/)(\.venv[^/]*|node_modules|\.env[^/]*|auth\.json|[^/]*\.sqlite[^/]*|openai-codex-accounts\.json[^/]*|tasks|releases)(/|$)")


def run(*command: str, **kwargs) -> str:
    done = subprocess.run(command, capture_output=True, text=True, timeout=300, **kwargs)
    if done.returncode != 0:
        raise SystemExit(f"command failed ({done.returncode}): {' '.join(command)}\n{done.stderr[-2000:]}")
    return done.stdout


def main() -> None:
    version = run(sys.executable, "-c", "import tomllib;print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])", cwd=ROOT).strip()
    with tempfile.TemporaryDirectory(prefix="codex-swap-verify-") as temp:
        out = Path(temp) / "dist"
        run("uv", "build", "--out-dir", str(out), cwd=ROOT)
        wheel = next(out.glob("*.whl"))
        sdist = next(out.glob("*.tar.gz"))
        names = zipfile.ZipFile(wheel).namelist()
        unexpected = [name for name in names if not WHEEL_ALLOWED.match(name)]
        assert not unexpected, f"unexpected wheel entries: {unexpected}"
        assert "codex_swap/cli.py" in names and "codex_swap/pool/store.py" in names
        # The macOS menu bar's optional extra (rumps), declared as Claude Swap's is.
        metadata = zipfile.ZipFile(wheel).read(next(n for n in names if n.endswith(".dist-info/METADATA"))).decode()
        assert "Provides-Extra: menubar" in metadata, "the menubar extra is missing from METADATA"
        rumps = [line for line in metadata.splitlines() if line.startswith("Requires-Dist: rumps")]
        assert len(rumps) == 1 and all(part in rumps[0] for part in (">=0.4.0", "sys_platform == 'darwin'",
                                                                     "extra == 'menubar'")), rumps
        members = [m.name.split("/", 1)[-1] for m in tarfile.open(sdist).getmembers()]
        leaked = [m for m in members if SDIST_FORBIDDEN.search(m)]
        assert not leaked, f"sdist contains local files: {leaked}"

        venv = Path(temp) / "venv"
        run("uv", "venv", "--quiet", str(venv))
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run("uv", "pip", "install", "--quiet", "--python", str(python), str(wheel))
        # The dashboard imports these lazily, so check them directly: the wheel must pull them in.
        run(str(python), "-c", "import textual, truststore, aiohttp, brotli, codex_swap.tui")
        command = venv / ("Scripts/codex-swap.exe" if os.name == "nt" else "bin/codex-swap")
        home = Path(temp) / "home"
        (home / ".codex" / "multi-auth").mkdir(parents=True)
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(home / ".codex"),
               "CODEX_MULTI_AUTH_DIR": str(home / ".codex" / "multi-auth"), "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_DATA_HOME": str(home / ".local" / "share"), "APPDATA": str(home / "AppData")}
        assert run(str(command), "--version", env=env, cwd=home).strip() == f"codex-swap {version}"
        alias = venv / ("Scripts/coswap.exe" if os.name == "nt" else "bin/coswap")
        assert run(str(alias), "--version", env=env, cwd=home).strip() == f"codex-swap {version}"
        listed = json.loads(run(str(command), "list", "--json", env=env, cwd=home))
        assert listed["schemaVersion"] == 1 and listed["accounts"] == []
    print(f"Wheel and sdist allowlists, private install and empty-home commands verified ({version}).")


if __name__ == "__main__":
    main()
