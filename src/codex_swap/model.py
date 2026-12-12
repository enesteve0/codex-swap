"""Account rows, exact references, selection rules and pure pool edits (ported from the TypeScript version)."""
from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence

from .pool._js import js_trim
from .pool.record_id import resolve_record_id

Operation = Literal["switch", "enable", "disable", "remove", "auto", "autoswitch", "restore-auto"]
Health = Literal["Ready", "Disabled", "Workspace disabled", "Needs sign-in", "Cooling down"]
MAX_SAFE_INTEGER = 2**53 - 1


class SelectionError(Exception):
    """A user-facing selection problem; the message is safe to display."""


class PinMoved(SelectionError):
    """The pin no longer names the account an auto-switch engine pinned, so it is not the engine's
    to clear (the user pinned another account, or returned to automatic selection)."""


class AmbiguousSelection(SelectionError):
    """An email that names more than one saved workspace; ``rows`` are the candidates."""

    def __init__(self, message: str, rows: list[Row]) -> None:
        super().__init__(message)
        self.rows = rows


@dataclass(frozen=True)
class AccountRef:
    """A saved entry's record identity plus its selected workspace."""
    id: str
    workspace: str


@dataclass(frozen=True)
class Row:
    ref: AccountRef
    slot: int
    email: str
    workspace: str
    health: Health
    enabled: bool
    # The account's alias from Codex Swap's own accounts.json (not the pool); "" when none.
    alias: str = ""
    # Its own switch-away line from accounts.json (`coswap threshold`); None follows autoswitch.threshold.
    threshold: float | None = None
    # Whether a pin could route to it now (``unroutable`` is None): Claude Swap's "switchable". A pin
    # has no fallback, so the auto-switch engine targets only these.
    routable: bool = True
    # The ChatGPT account id the row is bound to (its ``accountId``), "" when it has none. A server-side
    # id, the same on every machine that signed in to the account (``list --json``'s ``accountId``).
    account_id: str = ""

    @property
    def label(self) -> str:
        return f"#{self.slot} {self.email} · {self.workspace}"


# A workspace label that ends in its id, as auth.claims builds them ("Token account [id:9d9b5f]",
# "Team (team, role:owner) [id:aa11bb]", "ID token account [id:cc22dd]").
_LABEL_WITH_ID = re.compile(r"(?P<name>.+) \[id:(?P<id>[^\[\]]*)\]")


def workspace_tag(workspace: str) -> str:
    """The workspace tag every listing draws (``coswap list``, ``status`` and each dashboard view):
    "[Business]", and for a label that already carries its id "[Token account · id:9d9b5f]"
    rather than the nested "[Token account [id:9d9b5f]]". Display only: the stored label and the
    JSON output keep the label as it is."""
    match = _LABEL_WITH_ID.fullmatch(workspace)
    return f"[{match['name']} · id:{match['id']}]" if match else f"[{workspace}]"


@dataclass(frozen=True)
class Window:
    used_percent: float
    reset_at_ms: float | None = None
    # The window's length as the workspace reported it, for pace (seconds). Not part of equality:
    # two readings of the same use and reset are the same reading.
    length_seconds: float | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Quota:
    observed_at: float
    five_hour: Window | None = None
    weekly: Window | None = None
    unavailable: bool = False
    # The subscription plan the usage response named ("plus", "pro", "team", …), when it named one.
    plan_type: str | None = None
    # When the reading that named plan_type was taken (ms), where that is not observed_at: a newer
    # cached quota shown in the stored reading's place keeps the stored plan and its age. Display
    # only, so not part of equality.
    plan_at: float | None = field(default=None, compare=False)
    # Why the usage store's last request for this account failed, as a known failure kind
    # (usage_store.failure_kind), for the card's "usage unavailable · …" note or, for the usage
    # endpoint's refusal of the login (usage.AUTH_KINDS), the card's state line. Display only, so not
    # part of equality.
    last_error: str | None = field(default=None, compare=False)
    # The code the server named with that failure ("token_revoked", ...), when it named one. Display
    # only, so not part of equality.
    error_code: str | None = field(default=None, compare=False)


_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean(text: str) -> str:
    """Strip terminal controls and bidi overrides from untrusted labels."""
    return _CONTROLS.sub(" ", text)[:180]


def _selected_workspace(account: Mapping[str, Any]) -> Mapping[str, Any] | None:
    workspaces = account.get("workspaces") or []
    if workspaces:
        index = account.get("currentWorkspaceIndex") or 0
        return workspaces[index] if isinstance(index, int) and 0 <= index < len(workspaces) else None
    account_id = account.get("accountId")
    return {"id": account_id, "enabled": True} if account_id else None


def ref(account: Mapping[str, Any]) -> AccountRef:
    workspace = _selected_workspace(account) or {}
    return AccountRef(resolve_record_id(account), str(workspace.get("id") or ""))


def health(account: Mapping[str, Any], now_ms: float) -> Health:
    if account.get("enabled") is False:
        return "Disabled"
    workspace = _selected_workspace(account)
    if not workspace or workspace.get("enabled") is False:
        return "Workspace disabled"
    if account.get("authInvalidatedAt"):
        return "Needs sign-in"
    if (account.get("coolingDownUntil") or 0) > now_ms:
        return "Cooling down"
    return "Ready"


def unroutable(account: Mapping[str, Any], now_ms: float) -> str | None:
    """Why a pin on this entry could not route now, or None: not Ready, or blocked for the router
    by a rate-limit marker or cooldown it honours (proxy.policy.pin_skip_reason). A pin has no
    fallback, so an auto-switch target must pass this, not only the Ready check."""
    state = health(account, now_ms)
    if state != "Ready":
        return state
    from .proxy.policy import pin_skip_reason  # The router's rules import this module.
    return pin_skip_reason(account, now_ms)


def rows(accounts: list[Mapping[str, Any]], now_ms: float) -> list[Row]:
    result = []
    for index, account in enumerate(accounts):
        workspace = _selected_workspace(account) or {}
        workspace_id = str(workspace.get("id") or "")
        label = workspace.get("name") or (f"Workspace …{workspace_id[-8:]}" if workspace_id else "Workspace unavailable")
        account_id = account.get("accountId")
        result.append(Row(ref=ref(account), slot=index + 1, email=clean(account.get("email") or "Saved account"),
                          workspace=clean(str(label)), health=health(account, now_ms),
                          enabled=account.get("enabled") is not False,
                          routable=unroutable(account, now_ms) is None,
                          account_id=js_trim(account_id) if isinstance(account_id, str) else ""))
    return result


def selected_index(pool: Mapping[str, Any] | None) -> int | None:
    """The pin in pinned mode, otherwise the router's Codex cursor (upstream resolveActiveIndex)."""
    if not pool:
        return None
    for value in (pool.get("pinnedAccountIndex"), (pool.get("activeIndexByFamily") or {}).get("codex"), pool.get("activeIndex")):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def select_row(items: list[Row], selector: str) -> Row:
    """The row a command-line target names: a slot number, then an alias, then an email.

    Claude Swap's _resolve_account_identifier order and messages (realiti4/claude-swap, MIT). An
    alias can never be all digits, so it never shadows a slot; aliases and emails match without
    regard to case. An email shared by several workspaces raises AmbiguousSelection.
    """
    selector = selector.strip()
    if selector.isascii() and selector.isdigit():
        slot = int(selector)
        for row in items:
            if row.slot == slot:
                return row
        raise SelectionError(f"Account-{slot} does not exist")
    lowered = selector.lower()
    for row in items:
        if row.alias and row.alias.lower() == lowered:
            return row
    hits = [row for row in items if row.email.lower() == lowered]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        details = ", ".join(f"{row.slot} {workspace_tag(row.workspace)}" for row in hits)
        raise AmbiguousSelection(f"Email '{selector}' is ambiguous — matches accounts: {details}. "
                                 f"Use account number instead (e.g., coswap switch {hits[0].slot}).", hits)
    raise SelectionError(f"No account found with identifier: {selector}")


def place_windows(readings: list[Mapping[str, Any] | None]) -> dict[str, Window]:
    """Assign readings to the five-hour and weekly slots by window length (minutes).

    A reading without a length keeps its reported position; one whose length matches
    neither slot is left out rather than mislabeled.
    """
    placed: dict[str, Window] = {}
    for index, reading in enumerate(readings):
        if not reading:
            continue
        used = reading.get("used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used):
            continue
        minutes = reading.get("minutes")
        if not isinstance(minutes, (int, float)) or not math.isfinite(minutes):
            slot: str | None = "five_hour" if index == 0 else "weekly"
        else:
            slot = "five_hour" if minutes <= 360 else "weekly" if minutes >= 8640 else None
        if slot and slot not in placed:
            length = minutes * 60 if isinstance(minutes, (int, float)) and math.isfinite(minutes) and minutes > 0 else None
            placed[slot] = Window(float(used), reading.get("reset_at_ms"), length)
    return placed


def _locate(accounts: list[Mapping[str, Any]], target: AccountRef | None) -> int:
    """The index of the one saved entry matching `target` exactly."""
    hits = [i for i, account in enumerate(accounts) if target is not None and ref(account) == target]
    if len(hits) != 1:
        raise SelectionError("The selected account or workspace has changed. Reopen the account list.")
    return hits[0]


def _reorder(pool: Mapping[str, Any], order: list[int]) -> dict[str, Any]:
    """The pool with its rows in `order` (old indices), every index pointer following its row.

    The pin, the active index and each family cursor name the same entries afterwards, so the
    selection is unchanged and affinityGeneration is left alone. A bump would tell running
    codex-multi-auth routers to apply the pin's new index to the account lists they loaded
    before this write, which re-points it (docs/ARCHITECTURE.md, "Pool reorders").
    """
    revised = copy.deepcopy(dict(pool))
    revised["accounts"] = [revised["accounts"][old] for old in order]
    moved = {old: new for new, old in enumerate(order)}

    def follow(slot: object) -> object:
        return moved[slot] if isinstance(slot, int) and not isinstance(slot, bool) and slot in moved else slot

    for field in ("activeIndex", "pinnedAccountIndex"):
        if field in revised:
            revised[field] = follow(revised[field])
    if isinstance(revised.get("activeIndexByFamily"), dict):
        revised["activeIndexByFamily"] = {family: follow(slot) for family, slot in revised["activeIndexByFamily"].items()}
    return revised


def swap(pool: Mapping[str, Any] | None, first: AccountRef, second: AccountRef) -> dict[str, Any]:
    """Exchange two saved entries' slots, matching both exactly. Selection follows the entries."""
    if not pool or not pool["accounts"]:
        raise SelectionError("There are no saved accounts. Use Add account first.")
    a, b = _locate(pool["accounts"], first), _locate(pool["accounts"], second)
    order = list(range(len(pool["accounts"])))
    order[a], order[b] = b, a
    return _reorder(pool, order)


def move(pool: Mapping[str, Any] | None, target: AccountRef, slot: int) -> dict[str, Any]:
    """Move one saved entry to `slot` (1-based), shifting the entries in between by one.

    With the login write's append first, this is also how an entry is inserted at a slot.
    """
    if not pool or not pool["accounts"]:
        raise SelectionError("There are no saved accounts. Use Add account first.")
    count = len(pool["accounts"])
    if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= count:
        raise SelectionError(f"Choose a slot from 1 to {count}.")
    index = _locate(pool["accounts"], target)
    order = [i for i in range(count) if i != index]
    order.insert(slot - 1, index)
    return _reorder(pool, order)


def replace(pool: Mapping[str, Any] | None, occupant: AccountRef, target: AccountRef, slot: int,
            now_ms: float) -> dict[str, Any]:
    """`add --slot`'s overwrite: remove ``occupant`` by ``mutate``'s rules, then move ``target`` to
    ``slot``, or to the last slot when the removal left fewer.

    When a pin survives (the occupant was not the pinned entry), the pin keeps its account and only
    its index can move, so, like a reorder, the generation is left as it was. A bump would make a
    router loaded before this write apply the pin's new index to its old account list
    (docs/ARCHITECTURE.md, "Pool reorders"). Removing the pinned occupant drops the pin and keeps
    the removal's bump.
    """
    removed = mutate(pool, "remove", occupant, now_ms)
    revised = move(removed, target, min(slot, len(removed["accounts"])))
    if pool and "pinnedAccountIndex" in revised:
        if "affinityGeneration" in pool:
            revised["affinityGeneration"] = pool["affinityGeneration"]
        else:
            revised.pop("affinityGeneration", None)
    return revised


def mutate(pool: Mapping[str, Any] | None, operation: Operation, target: AccountRef | None, now_ms: float) -> dict[str, Any]:
    """Apply one dashboard edit to a freshly read pool, matching the saved entry exactly."""
    if not pool:
        raise SelectionError("There are no saved accounts. Use Add account first.")
    revised = copy.deepcopy(dict(pool))
    bump = True
    if operation == "auto":
        revised.pop("pinnedAccountIndex", None)
    else:
        index = _locate(revised["accounts"], target)
        account = revised["accounts"][index]
        families = revised.get("activeIndexByFamily") or {}
        if operation in ("switch", "autoswitch"):
            if health(account, now_ms) != "Ready":
                raise SelectionError("That account is unavailable. Check its login or enable it first.")
            if operation == "autoswitch" and unroutable(account, now_ms) is not None:
                # The auto-switch engine keeps the markers, so a target the router would skip
                # would leave the pin, which has no fallback, on an account that cannot serve.
                raise SelectionError("That account is rate-limited or cooling down. Choose another account.")
            revised["pinnedAccountIndex"] = index
            revised["activeIndex"] = index
            if operation == "switch":
                # Like the manager's own switch: a manual pin asks for a fresh upstream attempt.
                account.pop("rateLimitResetTimes", None)
            else:
                # The engine chose it for its headroom; the router's markers are still true.
                account["lastSwitchReason"] = "best"
            for family in families:
                families[family] = index
        elif operation == "restore-auto":
            # An auto-switch engine handing its pin back: automatic selection resumes at the
            # account it last chose. Only while the pin still names that account.
            pin = revised.get("pinnedAccountIndex")
            if not (isinstance(pin, int) and not isinstance(pin, bool) and pin == index):
                raise PinMoved("The pin no longer names the account the auto-switch engine pinned.")
            del revised["pinnedAccountIndex"]
            revised["activeIndex"] = index
            for family in families:
                families[family] = index
        elif operation == "remove":
            pin = revised.get("pinnedAccountIndex")
            # A pin below the removed entry keeps its account and only its index shifts, so
            # nothing needs re-applying. A generation bump would make running codex-multi-auth
            # routers apply the shifted index to the account lists they loaded before this write,
            # which names the entry above it (docs/ARCHITECTURE.md, "Pool reorders").
            bump = not (isinstance(pin, int) and not isinstance(pin, bool) and index < pin)
            del revised["accounts"][index]

            def remap(slot: int) -> int | None:
                return None if slot == index else slot - 1 if slot > index else slot

            fallback = next((i for i, a in enumerate(revised["accounts"]) if a.get("enabled") is not False), -1)
            active = remap(revised.get("activeIndex", 0))
            revised["activeIndex"] = active if active is not None else max(0, fallback)
            if "pinnedAccountIndex" in revised:
                pinned = remap(revised["pinnedAccountIndex"])
                if pinned is None:
                    del revised["pinnedAccountIndex"]
                else:
                    revised["pinnedAccountIndex"] = pinned
            for family, slot in list(families.items()):
                if isinstance(slot, int):
                    mapped = remap(slot)
                    families[family] = mapped if mapped is not None else revised["activeIndex"]
        else:
            account["enabled"] = operation == "enable"
            if operation == "disable" and revised.get("pinnedAccountIndex") == index:
                del revised["pinnedAccountIndex"]
    generation = revised.get("affinityGeneration", 0)
    if not isinstance(generation, int) or isinstance(generation, bool) or not 0 <= generation < MAX_SAFE_INTEGER:
        raise SelectionError("Account selection state is invalid.")
    if bump:
        revised["affinityGeneration"] = generation + 1
    return revised


def key(target: AccountRef) -> str:
    return json.dumps([target.id, target.workspace])


def identity(account: Mapping[str, Any]) -> str:
    """A saved row's identity, ``key(ref(account))``: its record identity and selected workspace.

    The one key every per-account record uses: ``accounts.json``, the usage store, the auto-switch
    engine, the session registry's ``account``, ``mappings.json`` and a ``coswap run`` session's pin
    in the router. It survives reorders and token refreshes (a refresh stores a legacy row's
    derived record id before rotating its token)."""
    return key(ref(account))


def index_of(accounts: Sequence[Mapping[str, Any]], account_key: str) -> int | None:
    """The 0-based slot of the row whose ``identity`` is ``account_key`` in this read of the pool, or
    None once it has left. Slots change with every swap, move, insert and removal; identities do not."""
    return next((index for index, account in enumerate(accounts) if identity(account) == account_key), None)
