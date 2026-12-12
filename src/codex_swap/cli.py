"""Command parsing, script output, dashboard entry and the sign-in handoff.

The verb table, help text and guards are ported from Claude Swap's cli.py (realiti4/claude-swap,
MIT): memorable verbs are rewritten into hidden flags for one main parser, and the verbs with
positional arguments (`run`, `map`, `unmap`, `alias`, `threshold`, `priority`, `swap`, `move`,
`config`) have their own parsers; `export`, `import` and `import-usage` run transfer.py, and
`upgrade` (alias `update`) upgrade.py, and `menubar` launch_agent.py and menubar.py. Differences,
for Codex Swap's contract: a usage error exits 1
(argparse exits 2), and in JSON mode it is printed as the error envelope; `auto` adds the
Codex-only `auto status` and `auto on`; `--debug` is global, stripped before any `--`.

Every command except `help` and `--version` first recovers the pin of an auto-switch loop that died
without stopping (autoswitch.recover_dead_owner); `upgrade` too, since that check is Codex Swap's own
and only writes when a loop died with its pin in place.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, NoReturn

from . import printer
from .accounts_meta import ACCOUNT_PRIORITY_MAX, ACCOUNT_THRESHOLD_MAX, ACCOUNT_THRESHOLD_MIN
from .backend import BackendError
from .json_output import error_envelope
from .logging_config import setup_logging
from .model import SelectionError

GENERIC_ERROR = "Codex Swap could not complete that operation. Check the local Codex setup."


class UsageError(Exception):
    """A command-line mistake. ``usage`` is the parser's usage line, printed above the message."""

    def __init__(self, message: str, usage: str = "", prog: str = "") -> None:
        super().__init__(message)
        self.usage = usage
        self.prog = prog


class _Exit(Exception):
    """argparse finished on its own (--help, --version) with this status."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class Parser(argparse.ArgumentParser):
    """argparse that reports instead of exiting, so main() keeps exit codes 0/1/130 and JSON mode."""

    def error(self, message: str) -> NoReturn:
        raise UsageError(message, self.format_usage(), self.prog)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            print(message, file=sys.stderr, end="")
        raise _Exit(status)


def _version() -> str:
    try:
        return version("codex-swap-tui")
    except PackageNotFoundError:  # Running from a source tree without an install.
        return "0+unknown"


def prog_name() -> str:
    """The command the user typed (`coswap` or `codex-swap`), else `coswap`."""
    name = os.path.basename(sys.argv[0] or "")
    for ext in (".exe", ".pyw", ".py"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    return name if name in ("coswap", "codex-swap") else "coswap"


# Root guard (Claude Swap's _guard_root and _is_running_in_container)


def running_in_container() -> bool:
    if os.environ.get("CONTAINER") or os.environ.get("container"):
        return True
    if sys.platform == "win32":
        return False
    if Path("/.dockerenv").exists():
        return True
    for probe, words in ((Path("/proc/1/cgroup"), ("docker", "lxc", "containerd", "kubepods")),
                         (Path("/proc/self/mountinfo"), ("docker", "overlay"))):
        try:
            if probe.exists() and any(word in probe.read_text() for word in words):
                return True
        except OSError:
            pass
    return False


def guard_root() -> None:
    """Refuse to run as root outside a container (POSIX only)."""
    if sys.platform != "win32" and os.geteuid() == 0 and not running_in_container():
        raise BackendError("Do not run this script as root (unless running in a container)")


# The main parser


_SUBCOMMAND_FLAGS = {
    "help": "--help", "list": "--list", "ls": "--list", "status": "--status", "add": "--add-account",
    "remove": "--remove-account", "rm": "--remove-account", "disable": "--disable-account",
    "enable": "--enable-account", "export": "--export", "import": "--import", "import-usage": "--import-usage",
    "purge": "--purge", "upgrade": "--upgrade", "update": "--upgrade", "tui": "--tui", "watch": "--watch",
    "menubar": "--menubar",
}


def translate_subcommand(argv: list[str]) -> list[str]:
    """Rewrite a leading verb into its hidden flag; a bare `switch` rotates, `switch <target>` jumps."""
    if not argv:
        return argv
    verb, rest = argv[0], argv[1:]
    if verb == "switch":
        if rest and not rest[0].startswith("-"):
            return ["--switch-to", *rest]
        return ["--switch", *rest]
    flag = _SUBCOMMAND_FLAGS.get(verb)
    return [flag, *rest] if flag is not None else argv


DESCRIPTION = """Multi-Account Switcher for Codex

Commands:
  %(prog)s help                       show this help
  %(prog)s list                       list managed accounts
  %(prog)s status                     show current account
  %(prog)s switch                     rotate to the next account
  %(prog)s switch <num|email>         switch to a specific account
  %(prog)s add                        add an account (browser sign-in)
  %(prog)s add <num|email>            sign in again to a saved account
  %(prog)s remove <num|email>         remove an account
  %(prog)s disable <num|email>        hold an account out of auto-rotation
  %(prog)s enable <num|email>         return a disabled account to rotation
  %(prog)s threshold <num|email> <pct>  set one account's switch-away point
  %(prog)s threshold <num|email> --unset  clear it (use the global default)
  %(prog)s threshold                  list the global default and overrides
  %(prog)s priority <num|email> <tier>  set priority (higher first; default 0)
  %(prog)s priority                   list account priorities
  %(prog)s run <num|email> [-- ...]   run Codex as an account, this terminal only
  %(prog)s run [-- ...]               run this dir's mapped account, else the pool
  %(prog)s map <num|email> [path]     map a directory to an account
  %(prog)s map                        list directory mappings
  %(prog)s unmap [path]               remove a directory mapping
  %(prog)s alias <num|email> <name>   set a short alias for an account
  %(prog)s alias <num|email> --unset  remove an account's alias
  %(prog)s alias                      list all aliases
  %(prog)s swap <a> <b>               exchange two accounts' slot numbers
  %(prog)s move <a> <slot>            assign an account to a slot (swaps with its account)
  %(prog)s auto                       switch automatically before limits (--once, --dry-run)
  %(prog)s auto status|on             show auto-switch state, or return to automatic
  %(prog)s config [set KEY VALUE]     show or change settings (settings.json)
  %(prog)s theme [dark|light|auto]    choose the color theme
  %(prog)s export <path>              export accounts
  %(prog)s import <path>              import accounts
  %(prog)s import-usage <path>        adopt usage another machine read (list --json)
  %(prog)s tui                        interactive dashboard (also: bare %(prog)s)
  %(prog)s watch                      dashboard, opened on the live watch page
  %(prog)s menubar                    macOS menu bar app, kept running by launchd
  %(prog)s menubar --service-status   is it running? does it start at login?
  %(prog)s upgrade                    self-upgrade to latest
  %(prog)s purge                      remove all codex-swap data

Aliases: ls=list  rm=remove  update=upgrade"""

EPILOG = """Flags combine with subcommands:
  %(prog)s switch --strategy best           # pick the account with most quota left
  %(prog)s switch --strategy next-available # rotate, skipping rate-limited accounts
  %(prog)s switch user@example.com
  %(prog)s list --json
  %(prog)s import-usage usage.json --hold 600  # adopt another machine's list --json
  %(prog)s add --slot 3                      # add to a specific slot
  %(prog)s add --alias dev                   # add and give it a short alias
  %(prog)s remove 2 --yes                    # remove without the confirmation prompt
  %(prog)s run 2 -- resume --all             # forward args after '--' to codex
  %(prog)s config set autoswitch.threshold 80

Add --debug to any command (before a run command's --) to log details to stderr as well."""


def _main_parser() -> Parser:
    parser = Parser(prog=prog_name(), usage="%(prog)s <command> [args] [options]", description=DESCRIPTION,
                    epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"codex-swap {_version()}")
    parser.add_argument("--json", action="store_true",
                        help="Emit machine-readable JSON to stdout (use with 'list', 'status', or 'switch')")
    parser.add_argument("--strategy", choices=["best", "next-available"], metavar="{best,next-available}",
                        help="With bare 'switch': pick the target by remaining 5h/7d quota. 'best' jumps to the "
                             "account with the most headroom; 'next-available' rotates to the next account, "
                             "skipping any at their limit")
    parser.add_argument("--slot", type=int, metavar="NUM", help="Specify slot number when adding account (use with 'add')")
    parser.add_argument("--account", metavar="NUM|EMAIL", help="Limit export to one account (use with 'export')")
    parser.add_argument("--alias", metavar="NAME", help="Set a short display alias for the account (use with 'add')")
    parser.add_argument("--force", action="store_true",
                        help="Overwrite existing accounts during import; with 'switch <num|email>', pin the account "
                             "again even when it is already pinned, clearing its rate-limit markers")
    parser.add_argument("--full", action="store_true",
                        help="Include each account's whole stored pool row in export (default: its login only)")
    parser.add_argument("--hold", type=float, metavar="SECONDS",
                        help="With 'import-usage': keep this machine from fetching the imported accounts for this "
                             "many seconds (0 lifts an earlier hold)")
    parser.add_argument("--yes", action="store_true",
                        help="Skip the confirmation prompt (use with 'add --slot', 'remove' or 'purge')")
    # `coswap menubar` runs the menu bar as a launchd service (launch_agent.py); these pick another
    # operation on that service, so at most one applies.
    service = parser.add_mutually_exclusive_group()
    service.add_argument("--install-service", action="store_true",
                         help="With 'menubar': register the menu bar to start at login and (re)start it now; plain "
                              "'coswap menubar' does this on first use (macOS)")
    service.add_argument("--uninstall-service", action="store_true",
                         help="With 'menubar': stop the menu bar and remove its LaunchAgent (macOS)")
    service.add_argument("--service-status", action="store_true",
                         help="With 'menubar': report whether the menu bar service is installed, running and set to "
                              "start at login")
    service.add_argument("--foreground", action="store_true",
                         help="With 'menubar': run the menu bar attached to this terminal instead of as the "
                              "background service")
    parser.add_argument("--auto-switch", dest="auto_switch", action="store_const", const=True, default=None,
                        help="With 'menubar' or 'menubar --install-service': turn the menu bar's auto-switch on (it "
                             "defaults to off)")
    parser.add_argument("--no-auto-switch", dest="auto_switch", action="store_const", const=False,
                        help="With 'menubar' or 'menubar --install-service': turn the menu bar's auto-switch off")
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--add-account", metavar="NUM|EMAIL", nargs="?", const="", help=argparse.SUPPRESS)
    for flag in ("--remove-account", "--disable-account", "--enable-account", "--switch-to"):
        group.add_argument(flag, metavar="NUM|EMAIL", help=argparse.SUPPRESS)
    for flag in ("--list", "--switch", "--status", "--purge", "--tui", "--watch", "--menubar", "--upgrade"):
        group.add_argument(flag, action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--export", metavar="PATH", help=argparse.SUPPRESS)
    group.add_argument("--import", dest="import_", metavar="PATH", help=argparse.SUPPRESS)
    group.add_argument("--import-usage", metavar="PATH", help=argparse.SUPPRESS)
    return parser


def _guards(parser: Parser, args: argparse.Namespace) -> None:
    """Claude Swap's modifier checks, in its order."""
    if not (args.add_account is not None or args.list or args.switch or args.status or args.purge or args.tui
            or args.watch or args.menubar or args.upgrade or args.remove_account is not None
            or args.disable_account is not None
            or args.enable_account is not None or args.switch_to is not None or args.export is not None
            or args.import_ is not None or args.import_usage is not None):
        parser.error(f"no command given — try '{prog_name()} help'")
    for subcommand, value in (("remove", args.remove_account), ("disable", args.disable_account),
                              ("enable", args.enable_account), ("switch", args.switch_to)):
        if value is not None and not value.strip():
            parser.error(f"'{subcommand}' requires a non-empty NUM|EMAIL")
    # An unset shell variable (`coswap export "$DEST"`) must not look like a completed backup.
    for subcommand, value in (("export", args.export), ("import", args.import_), ("import-usage", args.import_usage)):
        if value is not None and not value:
            parser.error(f"'{subcommand}' requires a non-empty PATH")
    if args.json and not (args.list or args.status or args.switch or args.switch_to):
        parser.error("--json can only be used with 'list', 'status', or 'switch'")
    if args.strategy is not None and not args.switch:
        parser.error("--strategy can only be used with bare 'switch'")
    if args.slot is not None and args.add_account is None:
        parser.error("--slot can only be used with 'add'")
    if args.account is not None and not args.export:
        parser.error("--account can only be used with 'export'")
    if args.alias is not None and args.add_account is None:
        parser.error("--alias can only be used with 'add'")
    if args.force and not (args.import_ or args.switch_to):
        parser.error("--force can only be used with 'import' or 'switch <num|email>'")
    if args.full and not args.export:
        parser.error("--full can only be used with 'export'")
    if args.hold is not None and args.import_usage is None:
        parser.error("--hold can only be used with 'import-usage'")
    if args.hold is not None and not (math.isfinite(args.hold) and args.hold >= 0):
        parser.error("--hold must be a non-negative number of seconds")
    if (args.install_service or args.uninstall_service or args.service_status or args.foreground) and not args.menubar:
        parser.error("--install-service, --uninstall-service, --service-status and --foreground can only be used "
                     "with 'menubar'")
    if args.auto_switch is not None and (not args.menubar or args.uninstall_service or args.service_status
                                         or args.foreground):
        parser.error("--auto-switch/--no-auto-switch can only be used with 'menubar' or 'menubar --install-service'")
    if args.yes and not (args.add_account is not None or args.remove_account or args.purge):
        parser.error("--yes can only be used with 'add', 'remove' or 'purge'")


# Verb parsers


def _account_parser(verb: str, description: str, epilog: str) -> Parser:
    return Parser(prog=f"{prog_name()} {verb}", description=description, epilog=epilog,
                  formatter_class=argparse.RawDescriptionHelpFormatter)


def _alias_command(argv: list[str], backend: Any) -> None:
    from . import switcher
    parser = _account_parser("alias", "Set, remove, or list a short display alias for an account. Once set, the "
                             "alias can be used anywhere an account number or email is accepted (switch, remove, "
                             "enable, disable, swap, move, threshold, priority).", """
Examples:
  coswap alias 2 dev
  coswap alias user@example.com dev
  coswap alias 2 --unset
  coswap alias                         # list all aliases
""")
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL",
                        help="Account to alias (number or email). Omit to list aliases.")
    parser.add_argument("alias_name", nargs="?", metavar="NAME",
                        help="Alias to set (letters, digits, ., -, _; not purely numeric).")
    parser.add_argument("--unset", action="store_true", help="Remove the account's alias")
    args = parser.parse_args(argv)
    if args.unset and args.alias_name:
        parser.error("--unset does not take a NAME argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.account is not None and not args.unset and not args.alias_name:
        parser.error("NAME is required (or pass --unset to remove the alias)")
    guard_root()
    if args.account is None:
        switcher.print_aliases(backend)
    else:
        switcher.set_alias(backend, args.account, None if args.unset else args.alias_name)


def _threshold_command(argv: list[str], backend: Any) -> None:
    from . import switcher
    parser = _account_parser("threshold", "Set, remove, or list a per-account switch-away threshold. The per-account "
                             "value replaces autoswitch.threshold for that account only, so one shared account can "
                             "reserve headroom without capping the whole fleet.", f"""
Examples:
  coswap threshold 2 85
  coswap threshold user@example.com 99.9
  coswap threshold 2 --unset           # back to the global default
  coswap threshold                     # list the global default and overrides

Valid range: {ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g} (percent used).
""")
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL", help="Account to set (number, email, or alias). Omit to list.")
    parser.add_argument("threshold", nargs="?", metavar="PCT",
                        help=f"Percent used at which to switch away ({ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g}).")
    parser.add_argument("--unset", action="store_true", help="Remove the account's override")
    args = parser.parse_args(argv)
    if args.unset and args.threshold:
        parser.error("--unset does not take a PCT argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.account is not None and not args.unset and args.threshold is None:
        parser.error("PCT is required (or pass --unset to remove the override)")
    guard_root()
    if args.account is None:
        switcher.print_thresholds(backend)
    else:
        switcher.set_threshold(backend, args.account, None if args.unset else args.threshold)


def _priority_command(argv: list[str], backend: Any) -> None:
    from . import switcher
    parser = Parser(prog=f"{prog_name()} priority",
                    description="Set or list account priority tiers for the optional priority-consume-first "
                                "strategy. Higher numbers are used first; accounts in the same tier are ordered by "
                                "soonest weekly reset.")
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL|ALIAS")
    parser.add_argument("priority", nargs="?", metavar="TIER",
                        help=f"Integer from 0 to {ACCOUNT_PRIORITY_MAX} (default 0)")
    parser.add_argument("--unset", action="store_true", help="Return to priority 0")
    args = parser.parse_args(argv)
    if args.unset and args.priority is not None:
        parser.error("--unset does not take a TIER argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL|ALIAS is required with --unset")
    if args.account is not None and args.priority is None and not args.unset:
        parser.error("TIER is required (or pass --unset)")
    guard_root()
    if args.account is None:
        switcher.print_priorities(backend)
    else:
        switcher.set_priority(backend, args.account, None if args.unset else args.priority)


RUN_EPILOG = """
Examples:
  coswap run 2
  coswap run user@example.com
  coswap run dev -- resume --all      # forward args after '--' to codex
  coswap run                          # this directory's mapped account, else the pool
"""


def _run_command(argv: list[str]) -> int:
    """`run [NUM|EMAIL] [--debug] [-- codex arguments]` (Claude Swap's _run_command): everything after
    the first `--` goes to Codex. The account is resolved by the launcher, which prints its notices to
    stderr, since stdout is Codex's."""
    if "--" in argv:
        split = argv.index("--")
        head, tail = argv[:split], argv[split + 1:]
    else:
        head, tail = argv, []
    parser = Parser(prog=f"{prog_name()} run", usage="%(prog)s [-h] [--debug] [NUM|EMAIL] [-- codex arguments]",
                    description="Launch Codex as a saved account in this terminal only (the shared pool's selection "
                                "and other terminals are unaffected). Without an account, the current directory's "
                                "mapping decides; with neither, the session follows the shared pool.",
                    formatter_class=argparse.RawDescriptionHelpFormatter, epilog=RUN_EPILOG)
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL",
                        help="Account to run (number, email, or alias). Omit to use the current directory's mapping "
                             "(see `coswap map`).")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args, extra = parser.parse_known_args(head)
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)} (Codex's arguments go after --)")
    guard_root()
    from .launcher import launch
    return launch(tail, account=args.account)


def _map_command(argv: list[str], backend: Any) -> None:
    """`map [NUM|EMAIL] [PATH]` (Claude Swap's _map_command): with no account, list the mappings."""
    from . import switcher
    parser = _account_parser("map", "Map a saved account to a directory so `coswap run` (with no account) "
                             "launches it there. With no arguments, lists all mappings.", """
Examples:
  coswap map 2 ~/work/client-app
  coswap map user@example.com          # map the current directory
  coswap map                           # list all mappings
""")
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL",
                        help="Account to map (number, email, or alias). Omit to list mappings.")
    parser.add_argument("path", nargs="?", metavar="PATH", help="Directory to map (default: current directory)")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)
    guard_root()
    if args.account is None:
        switcher.list_mappings(backend)
    else:
        switcher.map_directory(backend, args.account, args.path)


def _unmap_command(argv: list[str], backend: Any) -> None:
    """`unmap [PATH]` (Claude Swap's _unmap_command)."""
    from . import switcher
    parser = Parser(prog=f"{prog_name()} unmap",
                    description="Remove a directory → account mapping (default: current directory).")
    parser.add_argument("path", nargs="?", metavar="PATH", help="Directory to unmap (default: current directory)")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)
    guard_root()
    switcher.unmap_directory(args.path)


def _swap_command(argv: list[str], backend: Any) -> None:
    from . import switcher
    parser = _account_parser("swap", "Exchange two accounts' slot numbers, so they trade places in `coswap list` and "
                             "as numeric targets. Aliases, thresholds, priorities and usage history move with their "
                             "account; the selection keeps its account.", """
Examples:
  coswap swap 1 2
  coswap swap dev user@example.com
""")
    parser.add_argument("first", metavar="NUM|EMAIL|ALIAS", help="One account")
    parser.add_argument("second", metavar="NUM|EMAIL|ALIAS", help="The other account")
    args = parser.parse_args(argv)
    guard_root()
    switcher.swap_accounts(backend, args.first, args.second)


def _move_command(argv: list[str], backend: Any) -> None:
    from . import switcher
    parser = _account_parser("move", "Assign an account to a slot number. Every slot from 1 to the number of saved "
                             "accounts is taken, so the account trades places with the one in that slot. Aliases, "
                             "thresholds, priorities and usage history move with the account.", """
Examples:
  coswap move user@example.com 1   move an account onto shortcut 1
  coswap move dev 1                by alias
  coswap move 2 1                  by number (swaps with slot 1)
""")
    parser.add_argument("account", metavar="NUM|EMAIL|ALIAS", help="Account to move")
    parser.add_argument("slot", metavar="SLOT", help="Destination slot number")
    args = parser.parse_args(argv)
    guard_root()
    switcher.move_account(backend, args.account, args.slot)


def _config_command(argv: list[str]) -> dict | None:
    """`config [list|get KEY|set KEY VALUE|unset KEY|path]` with strict validation (settings.py)."""
    from . import settings
    from .printer import dimmed, muted, warning
    key_lines = "\n".join(f"  {spec.dotted:<34}{spec.help} (default {settings.format_setting_value(spec.default)})"
                          for spec in settings.SETTING_SPECS.values())
    parser = Parser(prog=f"{prog_name()} config",
                    description="Read and edit codex-swap settings (settings.json in the data directory).",
                    formatter_class=argparse.RawDescriptionHelpFormatter, epilog=f"""
Keys:
{key_lines}

Examples:
  coswap config                              # list effective settings
  coswap config get autoswitch.threshold
  coswap config set autoswitch.threshold 80
  coswap config set autoswitch.weeklyThreshold 97  # own line for the 7d window
  coswap config unset autoswitch.threshold   # back to the default
  coswap config path                         # where settings.json lives
""")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON to stdout (with list or get)")
    sub = parser.add_subparsers(dest="action", metavar="{list,get,set,unset,path}", parser_class=Parser)
    p_list = sub.add_parser("list", help="Show all effective settings (the default)")
    p_get = sub.add_parser("get", help="Print one setting's effective value")
    p_get.add_argument("key", metavar="KEY", help="Dotted key, e.g. autoswitch.threshold")
    for item in (p_list, p_get):
        # SUPPRESS: the subparser's False default would otherwise clobber a pre-verb --json.
        item.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="Emit machine-readable JSON to stdout")
    p_set = sub.add_parser("set", help="Validate and persist one setting")
    p_set.add_argument("key", metavar="KEY")
    p_set.add_argument("value", metavar="VALUE")
    p_unset = sub.add_parser("unset", help="Remove one setting (revert to the default)")
    p_unset.add_argument("key", metavar="KEY")
    sub.add_parser("path", help="Print the settings.json location")
    args = parser.parse_args(argv)
    json_mode = bool(getattr(args, "json", False))
    action = args.action or "list"
    if json_mode and action not in ("list", "get"):
        parser.error("--json can only be used with list or get")
    guard_root()
    if action == "path":
        print(settings.settings_path())
    elif action == "list":
        rows = settings.effective_settings()
        ignored = settings.unrecognized_keys()
        if json_mode:
            return {"schemaVersion": 1, "path": str(settings.settings_path()),
                    "settings": [{"key": spec.dotted, "value": value, "isSet": is_set} for spec, value, is_set in rows],
                    "unrecognized": [{"key": item.dotted, "suggestion": item.suggestion} for item in ignored]}
        key_w = max(len(spec.dotted) for spec, _, _ in rows)
        val_w = max(len(settings.format_setting_value(v)) for _, v, _ in rows)
        for spec, value, is_set in rows:
            line = f"{spec.dotted:<{key_w}}  {settings.format_setting_value(value):<{val_w}}"
            print(line if is_set else f"{line}  {dimmed('(default)')}")
        for item in ignored:
            warning(f"Warning: settings.json: {item.describe()}", file=sys.stderr)
    elif action == "get":
        spec = settings.setting_spec(args.key)
        value, is_set = next((v, s) for sp, v, s in settings.effective_settings() if sp is spec)
        if json_mode:
            return {"schemaVersion": 1, "key": spec.dotted, "value": value, "isSet": is_set}
        print(settings.format_setting_value(value))
    elif action == "set":
        value = settings.set_setting(args.key, args.value)
        print(f"{args.key} = {settings.format_setting_value(value)}")
    elif action == "unset":
        if settings.unset_setting(args.key):
            print(f"{args.key} unset (default: {settings.format_setting_value(settings.setting_spec(args.key).default)})")
        else:
            print(muted(f"{args.key} is not set; nothing to do"), file=sys.stderr)
    return None


THEME_NAMES = {"dark": "dark", "light": "light", "auto": "auto", "system": "auto"}


def _theme_command(argv: list[str], backend: Any) -> None:
    """`theme [dark|light|auto]`: a shortcut for `config set ui.theme` (``system`` is auto)."""
    if not argv:
        return _ui(backend, "theme")
    if len(argv) != 1 or argv[0].lower() not in THEME_NAMES:
        raise UsageError("theme takes one of: dark, light, auto (system is auto)",
                         f"usage: {prog_name()} theme [dark|light|auto]\n", f"{prog_name()} theme")
    guard_root()
    from . import settings
    value = settings.set_setting("ui.theme", THEME_NAMES[argv[0].lower()])
    print(f"ui.theme = {settings.format_setting_value(value)}")


def _ui(backend: Any, view: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise BackendError(f"The dashboard needs an interactive terminal. Use {prog_name()} list --json for scripts.")
    guard_root()
    from .tui import run_dashboard
    notice = ""
    while True:
        login = run_dashboard(backend, view, notice)
        if login is None:
            return
        # Browser sign-in runs in the plain terminal, then the dashboard comes back with the result.
        notice = _dashboard_sign_in(backend, login.target)
        view = "home"


def _dashboard_sign_in(backend: Any, target: Any) -> str:
    """The dashboard's sign-in, in the plain terminal. Each one that saved a login asks `add`'s "Add
    another account?" there (yes adds an account). Returns the last result, the notice the dashboard
    comes back with."""
    from . import switcher
    while True:
        try:
            result = backend.sign_in(target)
        except BackendError as error:
            return str(error)
        except Exception:  # noqa: BLE001 - never show raw upstream or network details
            return "Sign-in did not complete."
        if result.ref is None:
            return result.message
        print(result.message)
        if not switcher.add_another():
            return result.message
        target = None


AUTO_EPILOG = """
Exit codes with --once:
  0  switched to another account
  1  error (network trouble, lock contention, ...)
  2  no action needed
  3  blocked: wanted to switch but no viable target / all exhausted

Examples:
  coswap auto                       # foreground loop, switch at 90% used
  coswap auto --threshold 80        # switch earlier
  coswap auto --weekly-threshold 97 # let the weekly window run higher before switching
  coswap auto --json                # one JSON event per line (for scripts)
  coswap auto --once; echo $?       # single tick, outcome in exit code
  coswap auto --dry-run             # log decisions, never actually switch
  coswap auto status                # mode, selection, and whether a loop is running
  coswap auto on                    # clear the pin: back to automatic selection

A switch pins the chosen account. When the loop stops (Ctrl-C, SIGTERM, SIGHUP) it returns a pin
it set to automatic selection if the pool was in automatic mode before its first switch; a pin
that replaced one you set stays. A --once switch always keeps its pin (`coswap auto on` returns
to automatic). Only one live loop runs at a time.

Defaults live in settings.json in the data directory; flags override them.
"""


def _auto_parser() -> Parser:
    from .settings import AUTOSWITCH_STRATEGIES
    parser = Parser(prog=f"{prog_name()} auto", formatter_class=argparse.RawDescriptionHelpFormatter,
                    description="Automatically switch accounts when the active one nears its 5h/7d rate limit. Runs "
                                "a foreground polling loop; use --once for a single tick (cron-friendly). "
                                "`auto status` and `auto on` show the state and return to automatic selection.",
                    epilog=AUTO_EPILOG)
    parser.add_argument("--once", action="store_true", help="Evaluate once, maybe switch, and exit (exit code = outcome)")
    parser.add_argument("--json", action="store_true", help="Emit one machine-readable JSON event per line on stdout")
    parser.add_argument("--interval", type=float, metavar="SECONDS", help="Poll interval in loop mode (min 15; default 60)")
    parser.add_argument("--threshold", type=float, metavar="PCT",
                        help="Switch when the active account's 5h window (or any window, without a weekly line) "
                             "reaches this utilization (50-99.9; default 90)")
    parser.add_argument("--weekly-threshold", type=float, metavar="PCT",
                        help="Separate switch line for the 7-day window (50-99.9; default: the threshold). A flag "
                             "cannot unset a configured value; use 'coswap config unset'")
    parser.add_argument("--cooldown", type=float, metavar="SECONDS", help="Minimum time between proactive switches "
                                                                         "(default 300)")
    parser.add_argument("--strategy", choices=AUTOSWITCH_STRATEGIES, default=None,
                        help="Target selection: 'best' (most quota left; default), 'weekly-first' (switch at the "
                             "threshold like best, onto the account whose weekly window resets soonest), "
                             "'consume-first' (proactively use the account whose weekly window resets soonest), or "
                             "'priority-consume-first' (highest account priority, then soonest weekly reset; only "
                             "targets below all switch lines)")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate and report, but never switch or write state")
    return parser


def _auto_command(argv: list[str], backend: Any) -> int | None:
    """`auto [options]`: the auto-switch engine (Claude Swap's _auto_command), a foreground loop or one
    tick with --once. `auto status` and `auto on` are Codex Swap's own."""
    from . import switcher
    if argv and argv[0] in ("status", "on"):
        if len(argv) != 1:
            raise UsageError(f"auto {argv[0]} takes no arguments", f"usage: {prog_name()} auto [status|on]\n",
                             f"{prog_name()} auto")
        guard_root()
        if argv[0] == "status":
            return switcher.auto_status(backend)
        backend.change("auto", None)
        print("Automatic selection is on.")
        return None
    parser = _auto_parser()
    if argv and not argv[0].startswith("-"):
        parser.error("auto takes status, on, or options such as --once (see coswap auto --help)")
    args = parser.parse_args(argv)
    guard_root()
    try:
        return _run_auto_engine(args)
    except (BackendError, SelectionError) as error:
        if not args.json:
            raise
        # One line, like the events, so a JSONL reader can parse it.
        print(json.dumps(error_envelope(type(error).__name__, str(error)), ensure_ascii=False), flush=True)
        return 1


def _run_auto_engine(args: argparse.Namespace) -> int:
    import signal
    import time as _time

    from .autoswitch import AutoSwitchEngine, AutoSwitchEvent, pct_label
    from .sessions import refuse_session_shell
    from .settings import load_settings, merged_with_cli

    if not args.dry_run:
        # A live engine changes the shared selection: refused at start inside a session shell (Claude
        # Swap refuses its every switch there). A dry run writes nothing and stays allowed.
        refuse_session_shell()

    def jsonl_emit(event: AutoSwitchEvent) -> None:
        print(json.dumps(event.to_json(), ensure_ascii=False), flush=True)

    def human_emit(event: AutoSwitchEvent) -> None:
        stamp = _time.strftime("%H:%M:%S")
        line = event.human()
        if event.kind in ("switch", "automatic-restored"):
            line = printer.accent(line)
        elif event.kind in ("error", "account-quarantined"):
            line = printer.yellowed(line)
        elif event.kind in ("poll", "no-switch", "sleep"):
            line = printer.dimmed(line)
        print(f"{stamp}  {line}", flush=True)

    settings = merged_with_cli(load_settings(), args)
    engine = AutoSwitchEngine(None, settings, jsonl_emit if args.json else human_emit, dry_run=args.dry_run)
    if args.once:
        # A single tick never owns its pin, so nothing is handed back when it exits.
        return engine.tick().value
    if not args.dry_run:
        engine.claim()  # One live loop at a time: EngineBusy is the user-facing refusal.

    # Ctrl-C, SIGTERM (systemd stop) and SIGHUP (the terminal closed) all stop the loop, which then
    # hands its pin back. A second Ctrl-C interrupts at once.
    interrupted: list[int] = []

    def on_signal(signum: int, _frame: object) -> None:
        interrupted.append(signum)
        engine.stop()
        if signum == signal.SIGINT:
            signal.signal(signal.SIGINT, signal.default_int_handler)

    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            previous[signum] = signal.signal(signum, on_signal)
    try:
        if not args.json:
            weekly = (f", weekly {pct_label(settings.weekly_threshold)}%" if settings.weekly_threshold is not None else "")
            print(printer.dimmed(f"Auto-switch running: threshold {pct_label(settings.threshold)}%{weekly}, every "
                                 f"{settings.interval_seconds:.0f}s{' (dry-run)' if args.dry_run else ''} — Ctrl-C to stop"),
                  flush=True)
        code = engine.run_loop()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if signal.SIGINT in interrupted:
        print(f"\n{printer.dimmed('Auto-switch stopped')}", file=sys.stderr if args.json else sys.stdout, flush=True)
        return 130
    return code


# The menu bar (Claude Swap's _menubar_* helpers in cli.py; the service itself is launch_agent.py)


def _menubar_settings_path() -> Path:
    from . import data_paths
    return data_paths.menubar_settings_path()


def _set_menubar_auto_switch(enabled: bool) -> bool:
    """Set the menu bar's auto-switch toggle and return its previous value."""
    from .menubar import MenuBarSettings
    path = _menubar_settings_path()
    settings = MenuBarSettings.load(path)
    previous = settings.auto_switch_enabled
    settings.auto_switch_enabled = enabled
    settings.save(path)
    return previous


def _print_menubar_auto_switch(*, suggest_flag: bool) -> None:
    """Say whether the menu bar will switch accounts or only show usage.

    The toggle defaults to off and lives only in the menu, so a service installed from a terminal
    can run for weeks as a display while its owner believes it is switching (it only shows when an
    account hits its limit).
    """
    from .menubar import MenuBarSettings
    if MenuBarSettings.load(_menubar_settings_path()).auto_switch_enabled:
        print("  auto-switch: on")
        return
    hint = ("turn it on from the menu, or re-run with --auto-switch" if suggest_flag
            else f"turn it on from the menu, or run `{prog_name()} menubar --auto-switch`")
    printer.warning(f"  auto-switch: off -- the menu bar shows usage but will not switch accounts; {hint}",
                    file=sys.stderr)


def _rumps_installed() -> bool:
    import importlib.util
    return importlib.util.find_spec("rumps") is not None


def _menubar_extra_missing() -> str | None:
    """Why the menu bar cannot run here: the optional extra is not installed.

    Checked before anything touches launchd. A worker that exits on ``import rumps`` would give
    launchd a service that crash-loops at every login, which is strictly worse than the import error
    a foreground run shows. The remedy reinstalls the way this copy was installed (from GitHub, a
    package index or a checkout).
    """
    if _rumps_installed():
        return None
    from .menubar import missing_extra_message
    return missing_extra_message()


def _menubar_foreground(backend: Any, service_pid: int | None, *, worker: bool) -> int:
    """Run the menu bar in this process: launchd's job, or ``--foreground`` from a shell.

    A second instance beside the service would draw a second icon over the same accounts, so a shell
    run refuses while the service has a pid. launchd's own job is that pid, which is what ``worker``
    says.
    """
    if not worker and service_pid is not None:
        printer.error(f"The menu bar is already running as a service (pid {service_pid}). Quit it from the menu, or "
                      f"run '{prog_name()} menubar --uninstall-service', before running it in the foreground.")
        return 1
    # menubar is import-safe without the extra; a missing rumps surfaces from run() as a BackendError
    # with the install hint.
    from .menubar import run as menubar_run
    return menubar_run(backend)


def _menubar_start(args: argparse.Namespace) -> int:
    """Handle plain ``coswap menubar``: make the service run, say what happened, return.

    First setup registers the menu bar at login and says so, since a command that quietly arranged
    to run at every login would be a surprise. Later runs only make sure the service is up: a quit
    job is kickstarted, a plist pinning an old program is repaired, a running one is left alone and
    reported.
    """
    from . import launch_agent
    from .menubar import framework_build_warning
    from .printer import dimmed
    missing = _menubar_extra_missing()
    if missing:
        printer.error(missing)
        return 1
    unsupported = framework_build_warning()
    # Before ensure(): the menu bar reads its toggle once at launch, so a changed value needs the
    # write first and a running service restarted.
    previous = None
    if args.auto_switch is not None:
        previous = _set_menubar_auto_switch(args.auto_switch)
    toggled = previous is not None and previous != args.auto_switch
    try:
        result = launch_agent.ensure(restart=toggled)
    except BaseException:
        # Don't leave the toggle changed with no service behind it.
        if toggled:
            _set_menubar_auto_switch(previous)  # type: ignore[arg-type]
        raise

    prog = prog_name()
    pid = f" (pid {result['pid']})" if result["pid"] else ""
    action = result["action"]
    if action == "already-running":
        print(f"Menu bar is already running{pid}.")
    elif action == "first-setup":
        print(f"Menu bar started{pid}.")
        print(dimmed("  It keeps running after you close this terminal and starts at login. Settings \u2192 Start at "
                     f"login in the menu turns that off; {prog} menubar --uninstall-service removes it."))
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
    elif action == "restarted":
        why = "to apply the auto-switch setting" if toggled else "so the service runs the current build"
        print(f"Menu bar restarted{pid} {why}.")
    else:
        print(f"Menu bar started{pid}.")
        if not result["start_at_login"]:
            print(dimmed("  Start at login is off, so this lasts until you log out."))
    if result["switched_off"]:
        # macOS allowed this start; the switch only governs the start at login.
        printer.warning(f"  Switched off under {launch_agent.SYSTEM_SETTINGS_HINT}: it runs now because you asked, but "
                        "macOS will not start it at login until you turn that back on.", file=sys.stderr)
    _print_menubar_auto_switch(suggest_flag=True)
    if unsupported:
        # Said here too, not only at launch: the service survives reboots and shows nothing, which is
        # the worst version of the bug.
        printer.warning(unsupported, file=sys.stderr)
    return 0


def _menubar_service(args: argparse.Namespace) -> int:
    """Handle ``menubar --install-service|--uninstall-service|--service-status``."""
    from . import launch_agent
    from .printer import dimmed
    prog = prog_name()

    if args.install_service:
        # Installing a service for a menu bar that this interpreter cannot draw is the worst version
        # of the bug: it survives reboots and shows nothing. Say so here too, not only when the menu
        # bar is launched.
        from .menubar import framework_build_warning
        missing = _menubar_extra_missing()
        if missing:
            printer.error(missing)
            return 1
        unsupported = framework_build_warning()
        # Before install(): it restarts a running service, and the menu bar reads its toggle once at
        # launch.
        previous = None
        if args.auto_switch is not None:
            previous = _set_menubar_auto_switch(args.auto_switch)
        try:
            result = launch_agent.install()
        except BaseException:
            # Don't leave the toggle changed with no service behind it.
            if previous is not None and previous != args.auto_switch:
                _set_menubar_auto_switch(previous)
            raise
        print(f"Menu bar service installed ({result['label']}).")
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
        _print_menubar_auto_switch(suggest_flag=True)
        for key, old, new in result["profile_changes"]:
            printer.warning(f"  now follows {key}={new or '(unset)'} (was {old or '(unset)'}); the service manages "
                            "that profile from now on", file=sys.stderr)
        print(dimmed(f"It starts at login from now on; plain `{prog} menubar` is enough to start it again. Re-run "
                     f"this after a {prog} upgrade to point launchd at the new build."))
        if unsupported:
            # The hint printed above is about upgrades. A reinstall does not restart the service that
            # is already running, so say that here.
            printer.warning(unsupported + f"\n  Then run: {prog} menubar --install-service", file=sys.stderr)
        return 0

    if args.uninstall_service:
        result = launch_agent.uninstall()
        if result["was_loaded"] or result["removed"]:
            print("Menu bar service removed.")
            for path in result["removed"]:
                print(dimmed(f"  removed {path}"))
            if result["cleared_override"]:
                print(dimmed("  cleared its switch under Login Items & Extensions"))
        else:
            print("Menu bar service was not installed.")
        if result["bundle_error"]:
            printer.warning(f"  the wrapper app could not be removed: {result['bundle_error']}", file=sys.stderr)
        return 0

    result = launch_agent.status()
    if not result["configured"] and not result["loaded"]:
        print("Menu bar service is not installed.")
        print(dimmed(f"Start it with: {prog} menubar"))
        return 0
    state = result["state"] or ("loaded" if result["loaded"] else "stopped")
    pid = f" (pid {result['pid']})" if result["pid"] else ""
    print(f"Menu bar service: {state}{pid}")
    print(f"  starts at login: {'yes' if result['start_at_login'] else 'no'}")
    plist = result["plist"] if result["start_at_login"] else result["session_plist"]
    print(f"  plist: {plist or result['plist']}")
    if result["running_build"]:
        print(f"  build: {result['running_build']}")
    if result["stale_build"]:
        printer.warning(f"  installed build is {result['installed_build']}; plain `{prog} menubar` restarts it onto "
                        "that", file=sys.stderr)
    _print_menubar_auto_switch(suggest_flag=False)
    if result["switched_off"]:
        printer.warning(f"  switched off under {launch_agent.SYSTEM_SETTINGS_HINT}; macOS will not start it at login "
                        "until you turn that back on", file=sys.stderr)
    if not result["configured"]:
        print(dimmed("launchd still has it loaded, but the plist is gone."))
    return 0


def _menubar_command(args: argparse.Namespace, backend: Any) -> int:
    """`menubar` (Claude Swap's dispatch): refused off macOS; the service flags; launchd's own worker
    (recognised by pid) and --foreground run the menu bar here; everything else asks launchd to run
    it and returns."""
    if sys.platform != "darwin":
        printer.error("The menu bar is only available on macOS.")
        return 1
    if args.install_service or args.uninstall_service or args.service_status:
        return _menubar_service(args)
    from . import launch_agent
    service_pid = launch_agent.service_pid()
    worker = service_pid is not None and service_pid == os.getpid()
    if args.foreground or worker:
        return _menubar_foreground(backend, service_pid, worker=worker)
    return _menubar_start(args)


# How long purge waits for a booted-out menu bar to hand its engine's pin back: the menu bar's own
# bounded wait after a SIGTERM, plus a margin.
MENUBAR_PURGE_WAIT_S = 20.0


def _remove_menubar_for_purge() -> dict | None:
    """Claude Swap's purge also removes the menu bar's LaunchAgent, wrapper app and logs, which live
    outside the data root ("all traces" means them too). Only for a purge that goes ahead: a refused
    or cancelled purge leaves the menu bar alone.

    Codex: this runs once the purge is confirmed and BEFORE the data root goes (Claude Swap removes the
    menu bar after). A menu bar with auto-switch on owns the pin it set, and the bootout's SIGTERM makes
    it hand that back, which needs its ownership record in autoswitch_state.json. So the purge waits
    (bounded) until the booted-out worker no longer owns the pins, and hands back the pin of one that
    died first, while the record still exists."""
    import time

    from . import data_paths, launch_agent
    from .autoswitch import engine_status, recover_dead_owner
    try:
        worker = launch_agent.service_pid()
        gone = launch_agent.uninstall(data_dir=data_paths.data_root())
    except BackendError as error:
        printer.warning(f"Menu bar service not removed: {error}", file=sys.stderr)
        return None
    if worker is not None:
        deadline = time.monotonic() + MENUBAR_PURGE_WAIT_S
        while (status := engine_status()).running and status.pid == worker and time.monotonic() < deadline:
            time.sleep(0.1)
        try:
            recover_dead_owner()
        except Exception as error:  # noqa: BLE001 - the purge goes on; the warning below says what is left
            import logging
            logging.getLogger("codex-swap").warning("Auto-switch pin recovery failed: %s", type(error).__name__)
        status = engine_status()
        if status.running and status.pid == worker:
            printer.warning("The menu bar's auto-switch engine did not hand its pin back in time; run "
                            f"`{prog_name()} auto on` to return to automatic selection.", file=sys.stderr)
    return gone


def recover_engine_pin(argv: list[str]) -> None:
    """Crash recovery at a command's start: hand back the pin of an auto-switch loop that died
    without stopping. Never raises and never prints to stdout; a quick read when there is nothing
    to recover. Skipped for help and --version."""
    head = argv[: argv.index("--")] if "--" in argv else argv
    if (head and head[0] == "help") or any(arg in ("-h", "--help", "--version") for arg in head):
        return
    try:
        from .autoswitch import recover_dead_owner
        restored = recover_dead_owner()
    except Exception as error:  # noqa: BLE001 - recovery must never stop the command
        import logging
        logging.getLogger("codex-swap").warning("Auto-switch pin recovery failed: %s", type(error).__name__)
        return
    if restored is not None:
        print(printer.dimmed(f"Automatic selection restored: a stopped auto-switch loop had pinned "
                             f"Account-{restored.ref.get('number')}."), file=sys.stderr)


def _close_log() -> None:
    import logging
    logger = logging.getLogger("codex-swap")
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


def run(argv: list[str], backend: Any) -> int | None:
    """Run one command. Returns an exit code when the command has its own (Codex's, for run)."""
    from . import switcher
    recover_engine_pin(argv)
    verb = argv[0] if argv else None
    if verb == "run":
        return _run_command(argv[1:])
    commands = {"auto": _auto_command, "alias": _alias_command, "threshold": _threshold_command,
                "priority": _priority_command, "swap": _swap_command, "move": _move_command, "theme": _theme_command,
                "map": _map_command, "unmap": _unmap_command}
    if verb in commands:
        return commands[verb](argv[1:], backend)
    if verb == "config":
        payload = _config_command(argv[1:])
        if payload is not None:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return None
    # Bare coswap in an interactive terminal opens the dashboard; scripts get the usage error.
    if not argv and sys.stdout.isatty() and sys.stdin.isatty():
        argv = ["tui"]

    parser = _main_parser()
    args = parser.parse_args(translate_subcommand(argv))
    _guards(parser, args)
    if args.upgrade:
        # Claude Swap runs the self-upgrade before its switcher and its root check, so neither
        # the root guard nor the run-session guard applies.
        from .upgrade import run_self_upgrade
        try:
            return run_self_upgrade()
        except KeyboardInterrupt:
            print(f"\n{printer.dimmed('Upgrade cancelled')}")
            return 130
    guard_root()
    payload: dict | None = None
    if args.add_account is not None:
        # In a terminal, each sign-in that saved a login asks "Add another account?". The target, --slot
        # and --alias belong to the first; each next sign-in adds an account.
        target, slot, alias = args.add_account or None, args.slot, args.alias
        while (switcher.add_account(backend, target, slot=slot, alias=alias, assume_yes=args.yes)
               and switcher.add_another()):
            target = slot = alias = None
    elif args.remove_account:
        switcher.remove_account(backend, args.remove_account, assume_yes=args.yes)
    elif args.disable_account is not None:
        switcher.set_disabled(backend, args.disable_account, True)
    elif args.enable_account is not None:
        switcher.set_disabled(backend, args.enable_account, False)
    elif args.list:
        payload = switcher.list_accounts(backend, as_json=args.json)
    elif args.switch:
        payload = switcher.switch(backend, strategy=args.strategy, as_json=args.json)
    elif args.switch_to:
        payload = switcher.switch_to(backend, args.switch_to, force=args.force, as_json=args.json)
    elif args.status:
        payload = switcher.status(backend, as_json=args.json)
    elif args.purge:
        menubar: list[dict | None] = []
        before_delete = (lambda: menubar.append(_remove_menubar_for_purge())) if sys.platform == "darwin" else None
        switcher.purge(args.yes, close_log=_close_log, before_delete=before_delete)
        gone = menubar[0] if menubar else None
        if gone is not None and (gone["was_loaded"] or gone["removed"]):
            print("Removed the menu bar service, its app bundle and logs.")
    elif args.export:
        from .transfer import export_accounts
        export_accounts(args.export, account=args.account, full=args.full)
    elif args.import_:
        from .transfer import import_accounts
        import_accounts(args.import_, force=args.force)
    elif args.import_usage:
        from .transfer import import_usage
        import_usage(args.import_usage, hold_s=args.hold)
    elif args.tui:
        _ui(backend, "home")
    elif args.watch:
        _ui(backend, "watch")
    elif args.menubar:
        return _menubar_command(args, backend)
    if args.json and payload is not None:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return None


def split_debug(argv: list[str]) -> tuple[list[str], bool]:
    """Remove the global --debug flag. Everything after `--` belongs to Codex and is kept as is."""
    cut = argv.index("--") if "--" in argv else len(argv)
    head = [arg for arg in argv[:cut] if arg != "--debug"]
    return head + argv[cut:], len(head) != cut


def json_mode(argv: list[str]) -> bool:
    """Whether stdout must stay JSON: `list`, `status` or `switch` with --json, `config` with --json
    (it allows that with list and get only), and `auto --json` (one JSON event per line)."""
    if not argv or "--json" not in argv[1:]:
        return False
    return argv[0] in ("list", "ls", "status", "switch", "config", "auto")


def _print_error(json_output: bool, error_type: str, message: str, usage: str = "", prog: str = "", *,
                 compact: bool = False) -> None:
    """In JSON mode stdout stays pure JSON: the error envelope goes there instead of a stderr line
    (on one line for `auto`'s JSONL)."""
    if json_output:
        print(json.dumps(error_envelope(error_type, message), indent=None if compact else 2, ensure_ascii=False))
    elif error_type == "UsageError":
        print(f"{usage}{prog or prog_name()}: error: {message}", file=sys.stderr)
    else:
        printer.error(f"Error: {message}")


def main(argv: list[str] | None = None, backend: Any = None) -> int:
    """Exit status: the command's own (Codex's, for run), else 0, 1 for an error, 130 for Ctrl-C."""
    argv, debug = split_debug(sys.argv[1:] if argv is None else argv)
    printer.reset()
    printer.force_utf8_output()
    logger = setup_logging(debug)
    as_json = json_mode(argv)
    logger.debug("command: %s", argv[0] if argv else "dashboard")
    try:
        try:
            from . import settings
            if not as_json:
                printer.set_theme(settings.load_ui_settings().theme)
        except Exception:  # noqa: BLE001 - the palette is cosmetic
            pass
        if backend is None:
            from .local import LocalBackend
            backend = LocalBackend()
        code = run(argv, backend)
        return 0 if code is None else code
    except _Exit as done:
        return done.status
    except UsageError as error:
        logger.debug("command refused: UsageError")
        _print_error(as_json, "UsageError", str(error), error.usage, error.prog, compact=argv[:1] == ["auto"])
    except (BackendError, SelectionError) as error:
        logger.debug("command refused: %s", type(error).__name__)
        _print_error(as_json, type(error).__name__, str(error), compact=argv[:1] == ["auto"])
    except KeyboardInterrupt:
        # stderr in JSON mode, so stdout stays parseable.
        print("\n" + printer.dimmed("Operation cancelled"), file=sys.stderr if as_json else sys.stdout)
        return 130
    except Exception as error:  # noqa: BLE001 - upstream and system errors can carry raw data
        # Only the type: messages from system and network errors can carry paths or response text.
        logger.warning("Unexpected error: %s", type(error).__name__)
        _print_error(as_json, "Error", GENERIC_ERROR)
    return 1
