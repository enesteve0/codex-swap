"""Tool settings persisted at ``<data root>/settings.json``.

Ported from Claude Swap's settings.py (realiti4/claude-swap, MIT). One versioned JSON file for
user-tunable Codex Swap preferences, written atomically with 0600/0700 modes. Version 1 carries
the ``autoswitch``, ``ui`` and ``updates`` sections; Claude Swap's ``run`` and ``usage`` sections
and its API-key and per-model keys have no Codex equivalent (see docs/PYTHON-PORT.md). Unknown
keys survive a round trip.

Reading is forgiving: a missing or corrupt file yields defaults with a logged warning, never a
crash, and a value out of range is clamped. Writing is strict: ``set_setting`` validates the
value, and a corrupt file is refused rather than replaced. A key nothing reads (a typo, or a key
from another version) is kept in the file but changes nothing; ``unrecognized_keys`` finds those,
with a "did you mean" suggestion when one is close.

The first load also carries the theme from the old preferences file
(``~/.config/codex-swap/preferences.json``, or under ``XDG_CONFIG_HOME`` / Windows ``APPDATA``)
into ``ui.theme``, once: only while ``settings.json`` does not exist yet. The old file is never
deleted.
"""
from __future__ import annotations

import dataclasses
import difflib
import json
import logging
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import data_paths
from .backend import BackendError
from .fsutil import atomic_write_json, atomic_write_text, make_private_dirs, publish_target, read_text_with_retry

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
AUTOSWITCH_STRATEGIES = ("best", "weekly-first", "consume-first", "priority-consume-first")
THEME_CHOICES = ("dark", "light", "auto")
ORG_TAG_CHOICES = ("auto", "on", "off")
# The old preferences file's values, as the TypeScript app and prefs.py saved them.
LEGACY_THEMES = {"System": "auto", "Dark": "dark", "Light": "light"}

_logger = logging.getLogger("codex-swap")


class ConfigError(BackendError):
    """A settings problem whose message is safe to show as is."""


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for the auto-switch engine (P3).

    ``threshold`` is the switch line for the five-hour window and, while ``weekly_threshold`` is
    unset, for the weekly window too. A target must beat the active account by at least
    ``hysteresis_pct`` points of headroom, so two accounts at the line never ping-pong.
    """

    threshold: float = 90.0
    weekly_threshold: float | None = None
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"
    unhealthy_ticks: int = 3


@dataclass(frozen=True)
class UiSettings:
    """Appearance. ``theme``: ``auto`` follows the terminal background. ``org_tag``: when listings
    draw the ``[workspace]`` tag: ``on``, ``off`` or ``auto`` (only on accounts sharing an email)."""

    theme: str = "auto"
    org_tag: str = "auto"


@dataclass(frozen=True)
class UpdateSettings:
    """``check`` is Claude Swap's switch for its daily release lookup. Codex Swap has no update
    check, so the key is accepted and validated but has no effect."""

    check: bool = True


_SECTION_DEFAULT_SOURCES: dict[str, type] = {
    "autoswitch": AutoSwitchSettings,
    "ui": UiSettings,
    "updates": UpdateSettings,
}


@dataclass(frozen=True)
class SettingSpec:
    """One user-tunable key. The single source of bounds and choices for both the lenient clamp
    on load and the strict validation in ``set_setting``, so the two cannot drift."""

    section: str
    json_key: str
    field: str
    kind: str  # "float" | "int" | "bool" | "choice"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self) -> Any:
        return getattr(_SECTION_DEFAULT_SOURCES[self.section](), self.field)


SETTING_SPECS: dict[str, SettingSpec] = {spec.dotted: spec for spec in (
    SettingSpec("autoswitch", "threshold", "threshold", "float", 50.0, 99.9,
                help="Switch when the 5h window (or any window, if no weekly line) reaches this pct"),
    SettingSpec("autoswitch", "weeklyThreshold", "weekly_threshold", "float", 50.0, 99.9,
                help="Switch line for the 7d window (unset: threshold)"),
    SettingSpec("autoswitch", "intervalSeconds", "interval_seconds", "float", 15.0, 3600.0,
                help="Poll interval for the codex-swap auto loop, in seconds"),
    SettingSpec("autoswitch", "cooldownSeconds", "cooldown_seconds", "float", 0.0, 86400.0,
                help="Minimum seconds between proactive switches"),
    SettingSpec("autoswitch", "hysteresisPct", "hysteresis_pct", "float", 0.0, 50.0,
                help="A target must beat the active account by this many pct of headroom"),
    SettingSpec("autoswitch", "strategy", "strategy", "choice", choices=AUTOSWITCH_STRATEGIES,
                help="How auto-switch picks the target account"),
    SettingSpec("autoswitch", "unhealthyTicks", "unhealthy_ticks", "int", 1, 100,
                help="Consecutive failed polls before an account is unhealthy"),
    SettingSpec("ui", "theme", "theme", "choice", choices=THEME_CHOICES,
                help="Color theme; auto follows the terminal background"),
    SettingSpec("ui", "orgTag", "org_tag", "choice", choices=ORG_TAG_CHOICES,
                help="Show the [workspace] tag beside accounts; auto only where accounts share an email"),
    SettingSpec("updates", "check", "check", "bool",
                help="Kept for Claude Swap's settings; no effect (Codex Swap has no update check)"),
)}

_AUTOSWITCH_KEYS: dict[str, str] = {spec.field: spec.json_key for spec in SETTING_SPECS.values()
                                    if spec.section == "autoswitch"}

# Every key the loaders read, per section. Anything else in the file is read by nothing.
_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    section: tuple(spec.json_key for spec in SETTING_SPECS.values() if spec.section == section)
    for section in _SECTION_DEFAULT_SOURCES
}

# How alike two names must be (difflib ratio, ignoring case) to be offered as the intended
# spelling: one wrong, missing or extra character, or another word separator.
_TYPO_CUTOFF = 0.9
# A shortened name ("interval", "cooldown") is matched as a prefix instead; shorter than this
# is not a name.
_PREFIX_MIN_LENGTH = 3

_BOOL_WORDS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


@dataclass(frozen=True)
class UnrecognizedKey:
    """A key in settings.json that nothing reads, so it changes nothing.

    ``dotted`` is ``section.key`` inside a known section, else the bare top-level name.
    ``suggestion`` is the valid name it most resembles; it equals ``dotted`` for a setting
    written flat at the top level (``"autoswitch.threshold": 80``): right name, wrong place.
    """

    dotted: str
    suggestion: str | None = None

    def describe(self) -> str:
        if self.suggestion is None:
            hint = ""
        elif self.suggestion == self.dotted:
            section, _, key = self.dotted.partition(".")
            hint = f"; it belongs inside {section!r} as {key!r}"
        else:
            hint = f"; did you mean {self.suggestion}?"
        return f"{self.dotted!r} is not a key this version reads, so it has no effect{hint}"


def _root(root: Path | None) -> Path:
    return data_paths.data_root() if root is None else root


def settings_path(root: Path | None = None) -> Path:
    return _root(root) / SETTINGS_FILENAME


def legacy_preferences_path() -> Path:
    """The old theme file (the TypeScript app's and prefs.py's path)."""
    base = os.environ.get("XDG_CONFIG_HOME") or (sys.platform == "win32" and os.environ.get("APPDATA")) \
        or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "codex-swap" / "preferences.json"


# Reading


def _migrated(path: Path) -> dict:
    """settings.json does not exist: carry the old preferences theme into ``ui.theme``.

    Written only if settings.json still does not exist when the write lands, so a settings write
    racing it is never overwritten. A failed write leaves the theme in effect for this run.
    """
    try:
        theme = json.loads(legacy_preferences_path().read_text(encoding="utf-8")).get("theme")
    except (OSError, ValueError, AttributeError):
        return {}
    value = LEGACY_THEMES.get(theme) if isinstance(theme, str) else None
    if value is None:
        return {}
    raw = {"schemaVersion": SETTINGS_SCHEMA_VERSION, "ui": {"theme": value}}
    try:
        _create_exclusive(path, json.dumps(raw, indent=2))
    except FileExistsError:
        return _read_existing(path)
    except OSError as error:
        _logger.warning("Could not save the migrated theme to %s (%s)", path, error)
    else:
        _logger.info("Moved the saved theme (%s) into %s", theme, path)
    return raw


def _create_exclusive(path: Path, text: str) -> None:
    """Publish ``text`` at ``path`` only if nothing is there: a complete file or none."""
    make_private_dirs(path.parent)
    if sys.platform != "win32":
        os.chmod(path.parent, 0o700)
    temp = path.with_name(f".{path.name}.migrating.{os.getpid()}")
    atomic_write_text(temp, text)
    try:
        os.link(temp, path)  # Fails with FileExistsError when another writer got there first.
    except FileExistsError:
        raise
    except OSError:
        # A filesystem without hard links: the narrow check-then-replace is the fallback.
        if os.path.lexists(path):
            raise FileExistsError(path) from None
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def _read_existing(path: Path) -> dict:
    try:
        raw = json.loads(read_text_with_retry(path))
    except FileNotFoundError:  # A dangling symlink, or removed meanwhile.
        return {}
    except (OSError, ValueError) as error:
        _logger.warning("Could not read %s (%s); using defaults", path, error)
        return {}
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; using defaults", path)
        return {}
    return raw


def _read_raw(path: Path) -> dict:
    if not os.path.lexists(path):
        return _migrated(path)
    return _read_existing(path)


def _nearest(name: str, valid: tuple[str, ...]) -> str | None:
    """The valid name ``name`` most resembles: the only one it prefixes, else the nearest spelling."""
    by_lower = {value.lower(): value for value in valid}
    lowered = name.lower()
    if len(lowered) >= _PREFIX_MIN_LENGTH:
        longer = [value for low, value in by_lower.items() if low.startswith(lowered)]
        if len(longer) == 1:
            return longer[0]
    close = difflib.get_close_matches(lowered, by_lower, n=1, cutoff=_TYPO_CUTOFF)
    return by_lower[close[0]] if close else None


def _unrecognized(raw: dict) -> list[UnrecognizedKey]:
    """Keys in a parsed settings file that no loader reads, in file order."""
    found = []
    for name, value in raw.items():
        if name == "schemaVersion":
            continue
        known = _SECTION_KEYS.get(name)
        if known is None:
            flat = name if name in SETTING_SPECS else None
            found.append(UnrecognizedKey(name, flat or _nearest(name, tuple(_SECTION_KEYS))))
        elif isinstance(value, dict):
            for key in value:
                if key not in known:
                    near = _nearest(key, known)
                    found.append(UnrecognizedKey(f"{name}.{key}", f"{name}.{near}" if near else None))
    return found


def unrecognized_keys(root: Path | None = None) -> list[UnrecognizedKey]:
    """Keys in settings.json that nothing reads: they survive every write and do nothing."""
    return _unrecognized(_read_raw(settings_path(root)))


def log_unrecognized_keys(root: Path | None = None) -> None:
    """One warning per unrecognized key, for a long-running process to call once as it starts."""
    for item in unrecognized_keys(root):
        _logger.warning("settings.json: %s", item.describe())


def _clamped(settings: AutoSwitchSettings) -> AutoSwitchSettings:
    """Clamp values into the SETTING_SPECS ranges; a bad type falls back to the default."""

    def number(value: object, default: float | None, lo: float, hi: float) -> float | None:
        # json.loads accepts NaN and Infinity, and min/max pass NaN through unclamped.
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or (isinstance(value, float) and not math.isfinite(value)):
            return default
        return float(min(max(value, lo), hi))

    values: dict[str, Any] = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "autoswitch":
            continue
        value = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = number(value, spec.default, spec.lo, spec.hi)  # type: ignore[arg-type]
            values[spec.field] = int(clamped) if spec.kind == "int" and clamped is not None else clamped
        else:  # choice
            if value not in spec.choices:
                _logger.warning("settings.json: unsupported %s %r; using %r", spec.dotted, value, spec.default)
                value = spec.default
            values[spec.field] = value
    return AutoSwitchSettings(**values)


def load_settings(root: Path | None = None) -> AutoSwitchSettings:
    """The autoswitch section; a missing or corrupt file or field gives the defaults."""
    section = _read_raw(settings_path(root)).get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    values = {field: section[json_key] for field, json_key in _AUTOSWITCH_KEYS.items() if json_key in section}
    return _clamped(AutoSwitchSettings(**values))


def load_ui_settings(root: Path | None = None) -> UiSettings:
    """The ui section; a missing or corrupt file or a bad value gives its default."""
    section = _read_raw(settings_path(root)).get("ui")
    if not isinstance(section, dict):
        return UiSettings()
    fields = {}
    for spec in (SETTING_SPECS["ui.theme"], SETTING_SPECS["ui.orgTag"]):
        value = section.get(spec.json_key, spec.default)
        if spec.field == "theme" and isinstance(value, str) and value.lower() == "system":
            value = "auto"  # The earlier dashboard's name for auto.
        if value not in spec.choices:
            _logger.warning("settings.json: unsupported %s %r; using %r", spec.dotted, value, spec.default)
            value = spec.default
        fields[spec.field] = value
    return UiSettings(**fields)


def load_update_settings(root: Path | None = None) -> UpdateSettings:
    """The updates section; a missing or corrupt file or a non-boolean gives the default."""
    section = _read_raw(settings_path(root)).get("updates")
    default = UpdateSettings()
    if not isinstance(section, dict):
        return default
    check = section.get("check", default.check)
    if not isinstance(check, bool):
        _logger.warning("settings.json: updates.check %r is not true or false; using %r", check, default.check)
        return default
    return UpdateSettings(check=check)


def effective_settings(root: Path | None = None) -> list[tuple[SettingSpec, object, bool]]:
    """(spec, effective value, set in the file?) per key, in registry order (for ``config list``)."""
    raw = _read_raw(settings_path(root))
    loaded = {"autoswitch": load_settings(root), "ui": load_ui_settings(root), "updates": load_update_settings(root)}
    rows = []
    for spec in SETTING_SPECS.values():
        section = raw.get(spec.section)
        is_set = isinstance(section, dict) and spec.json_key in section
        rows.append((spec, getattr(loaded[spec.section], spec.field), is_set))
    return rows


def get_setting(dotted_key: str, root: Path | None = None) -> object:
    """The effective value of one key (for ``config get``)."""
    spec = setting_spec(dotted_key)
    return next(value for item, value, _ in effective_settings(root) if item is spec)


# Writing


def setting_spec(dotted_key: str) -> SettingSpec:
    """The spec for a dotted key; an unknown key raises with the valid list."""
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        raise ConfigError(f"unknown setting '{dotted_key}'\nValid keys: {', '.join(SETTING_SPECS)}")
    return spec


def parse_setting_value(spec: SettingSpec, raw_value: str) -> Any:
    """Strictly parse a command-line value: out of range or mistyped raises ConfigError."""
    if spec.kind == "bool":
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(f"{spec.dotted} expects true or false (or 1/0, yes/no), got '{raw_value}'")
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(f"{spec.dotted} must be one of: {', '.join(spec.choices)}")
        return raw_value
    try:
        value = int(raw_value) if spec.kind == "int" else float(raw_value)
    except ValueError:
        noun = "an integer" if spec.kind == "int" else "a number"
        hint = f"; use 'codex-swap config unset {spec.dotted}' to clear it" if spec.default is None else ""
        raise ConfigError(f"{spec.dotted} expects {noun}, got '{raw_value}'{hint}") from None
    if not spec.lo <= value <= spec.hi:  # type: ignore[operator]
        raise ConfigError(f"{spec.dotted} must be between {format_setting_value(spec.lo)} "
                          f"and {format_setting_value(spec.hi)}")
    return value


def format_setting_value(value: object) -> str:
    """A settings value the way settings.json writes it."""
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_raw_for_write(path: Path) -> dict:
    """The write path's read: a corrupt file is an error, never {} (which would replace it)."""
    if not os.path.lexists(path):
        return _migrated(path)
    try:
        text = read_text_with_retry(path)
    except FileNotFoundError:  # A dangling symlink: the write lands where it points.
        return {}
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"could not read {path}: {error}") from error
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON ({error}); fix or delete it before changing settings") from error
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} is not a JSON object; fix or delete it before changing settings")
    return raw


def _write(path: Path, raw: dict) -> None:
    try:
        atomic_write_json(path, raw)
    except OSError as error:
        raise ConfigError(f"could not write {publish_target(path)}: {error.strerror or error}") from error


def set_setting(dotted_key: str, raw_value: str, root: Path | None = None) -> Any:
    """Validate and save one key; returns the value.

    Writes only that key (and schemaVersion), never every default, so a later version's new
    default still applies to keys the user never set. Unknown keys and sections survive.
    """
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    path = settings_path(root)
    raw = _read_raw_for_write(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get(spec.section)
    if not isinstance(section, dict):
        section = {}
    section[spec.json_key] = value
    raw[spec.section] = section
    _write(path, raw)
    return value


def unset_setting(dotted_key: str, root: Path | None = None) -> bool:
    """Remove one key; False (and no write) when it was not set."""
    spec = setting_spec(dotted_key)
    path = settings_path(root)
    raw = _read_raw_for_write(path)
    section = raw.get(spec.section)
    if not isinstance(section, dict) or spec.json_key not in section:
        return False
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    del section[spec.json_key]
    if not section:
        del raw[spec.section]
    _write(path, raw)
    return True


def save_settings(settings: AutoSwitchSettings, root: Path | None = None) -> None:
    """Write the whole autoswitch section, preserving unknown keys and sections."""
    path = settings_path(root)
    raw = _read_raw_for_write(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        section[json_key] = getattr(settings, field)
    raw["autoswitch"] = section
    _write(path, raw)


def merged_with_cli(settings: AutoSwitchSettings, args: object) -> AutoSwitchSettings:
    """Overlay non-None command-line overrides (an argparse Namespace) onto settings."""
    overrides = {}
    for attr, field in (("threshold", "threshold"), ("weekly_threshold", "weekly_threshold"),
                        ("interval", "interval_seconds"), ("cooldown", "cooldown_seconds"),
                        ("strategy", "strategy")):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[field] = value
    return _clamped(dataclasses.replace(settings, **overrides)) if overrides else settings
