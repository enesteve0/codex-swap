"""The ``--json`` envelope and the account, usage and switch shapes of ``list``, ``status`` and
``switch``.

Ported from Claude Swap's json_output.py (realiti4/claude-swap, MIT). Scripts key off
``schemaVersion``; it changes only on a breaking change to a payload shape, so new fields are
additive and an optional field is absent rather than null. Codex Swap's script output never carries
a token, a record id or a response body. ``workspace`` stands for Claude Swap's
``organizationName``; ``list --json``'s additive ``accountId`` and ``workspaceId`` (the server-side
ids ``import-usage`` matches on) for its ``organizationUuid``. ``isOrganization`` has no counterpart.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import pace
from .format import reset_strings
from .model import Quota, Window

SCHEMA_VERSION = 1

# Plan names as the usage endpoint reports them (``plan_type``). An unknown value is shown as
# reported rather than as a guessed label, as Claude Swap does for an unknown tier.
PLAN_LABELS = {"free": "Free", "go": "Go", "plus": "Plus", "pro": "Pro", "team": "Team", "business": "Business",
               "enterprise": "Enterprise", "edu": "Edu"}

# The usage store's sentinels (usage.request_blocker) as Claude Swap's usageStatus values. Codex
# Swap never reads a disabled entry, so "disabled" is its own status. The usage endpoint's
# refusals of the saved login (usage.AUTH_KINDS) are decision sentinels too; a deactivated
# workspace or account has a status of its own, and an unexplained 401 reads as "unavailable".
_AUTH_STATUS = {"auth-revoked": "relogin_required", "account-deactivated": "account_deactivated",
                "workspace-deactivated": "workspace_deactivated", "auth-unknown": "unavailable"}
_SENTINEL_STATUS = {"token-expired": "token_expired", "needs-sign-in": "relogin_required", "disabled": "disabled",
                    **_AUTH_STATUS}


def versioned(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` with ``schemaVersion`` first."""
    return {"schemaVersion": SCHEMA_VERSION, **payload}


def error_envelope(error_type: str, message: str) -> dict[str, Any]:
    """The payload printed to stdout for a handled error in JSON mode (exit status 1)."""
    return {"schemaVersion": SCHEMA_VERSION, "error": {"type": error_type, "message": message}}


def timestamp(epoch_s: float) -> str:
    """An ISO-8601 UTC time with a ``Z``, to the second."""
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def plan_label(plan_type: str | None) -> str | None:
    if not plan_type:
        return None
    return PLAN_LABELS.get(plan_type.lower(), plan_type)


def _window_to_json(window: Window, now_ms: float) -> dict[str, Any]:
    out: dict[str, Any] = {"pct": window.used_percent}
    if window.reset_at_ms is not None:
        out["resetsAt"] = timestamp(window.reset_at_ms / 1000)
        cell = reset_strings(window.reset_at_ms, now_ms)
        if cell:
            out["countdown"], out["clock"] = cell
    return out


def _pace_fields(window: Window, fetched_at: float | None) -> dict[str, Any]:
    """Weekly pace (additive, JSON-only); ``projectedExhaustionAt`` is a straight-line estimate."""
    if fetched_at is None:
        return {}
    result = pace.compute_pace(window, fetched_at=fetched_at)
    if result is None:
        return {}
    out: dict[str, Any] = {"expectedPct": round(result.expected_pct, 1), "aheadOfPace": result.ahead}
    eta = pace.projected_exhaustion_ts(result, fetched_at=fetched_at)
    if eta is not None:
        out["projectedExhaustionAt"] = timestamp(eta)
    will_last = pace.will_last_to_reset(result)
    if will_last is not None:
        out["willLastToReset"] = will_last
    return out


def usage_to_json(quota: Quota, fetched_at: float | None, now_ms: float) -> dict[str, Any]:
    """Claude Swap's usage projection: ``fiveHour`` and ``sevenDay``, pace on the weekly window only."""
    out: dict[str, Any] = {}
    if quota.five_hour is not None:
        out["fiveHour"] = _window_to_json(quota.five_hour, now_ms)
    if quota.weekly is not None:
        out["sevenDay"] = {**_window_to_json(quota.weekly, now_ms), **_pace_fields(quota.weekly, fetched_at)}
    return out


def usage_fields(value: Quota | str | None, fetched_at: float | None, now_ms: float) -> tuple[str, dict | None]:
    """``(usageStatus, usage|None)`` for a decision value: a reading, a sentinel, or None."""
    if isinstance(value, Quota) and (value.five_hour is not None or value.weekly is not None):
        return "ok", usage_to_json(value, fetched_at, now_ms)
    if isinstance(value, str):
        return _SENTINEL_STATUS.get(value, "no_credentials"), None
    return "unavailable", None


def usage_freshness_fields(fetched_at: float | None, age_s: float | None) -> dict[str, Any]:
    if fetched_at is None:
        return {}
    fields: dict[str, Any] = {"usageFetchedAt": timestamp(fetched_at)}
    if age_s is not None:
        fields["usageAgeSeconds"] = round(age_s, 1)
    return fields


def usage_failure_fields(status: str, last_error: str | None, backoff_until: float | None,
                         error_code: str | None = None) -> dict[str, Any]:
    """``usageError`` (the failure kind), ``usageErrorCode`` (the code the server named, when it named
    one) and ``usageRetryAt`` (absent when no time lifts the failure), for an ``unavailable`` row and
    for one whose status the usage endpoint's refusal of its login decided."""
    if not last_error or (status != "unavailable" and _AUTH_STATUS.get(last_error) != status):
        return {}
    out: dict[str, Any] = {"usageError": last_error}
    if error_code:
        out["usageErrorCode"] = error_code
    if backoff_until is not None:
        out["usageRetryAt"] = timestamp(backoff_until)
    return out


def last_good_usage_fields(quota: Quota | None, fetched_at: float | None, age_s: float | None,
                           now_ms: float) -> dict[str, Any]:
    """The last reading for display, beside a null decision-grade ``usage``."""
    if quota is None or fetched_at is None or (quota.five_hour is None and quota.weekly is None):
        return {}
    out: dict[str, Any] = {"lastGoodUsage": usage_to_json(quota, fetched_at, now_ms),
                           "lastGoodFetchedAt": timestamp(fetched_at)}
    if age_s is not None:
        out["lastGoodAgeSeconds"] = round(age_s, 1)
    return out


def plan_fields(plan_type: str, fetched_at: float) -> dict[str, Any]:
    return {"label": plan_label(plan_type), "planType": plan_type, "fetchedAt": timestamp(fetched_at)}


def account_ref(number: int | None, email: str) -> dict[str, Any]:
    """A minimal account reference, used for switch ``from`` and ``to``."""
    return {"number": number, "email": email}
