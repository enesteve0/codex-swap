"""The pool file format: normalize what is read, serialize what is written.

`normalize` ports codex-multi-auth's normalizeAccountStorage (storage.js:1352-1470), which
both apps run on every read. It follows JS semantics on purpose, including how junk values
coerce, because the Python app and upstream's router read and write the same file.
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Callable

from ._js import (
    is_finite_number, is_number, is_safe_integer, js_double, js_less_than, js_number, js_strict_equal,
    js_to_number, js_trim, js_truthy,
)

MODEL_FAMILIES = ("gpt-5-codex", "codex-max", "codex", "gpt-5.2", "gpt-5.1")  # request/helpers/model-map.js:17
_INVALIDATION_KEYS = ("authInvalidatedAt", "authInvalidationErrorCode")

Ref = tuple[str | None, str | None, str | None]  # (accountId, email key, refresh token)
Account = dict[str, Any]


def _identity_key(value: object, field: str) -> str | None:
    # storage/identity.js:1-25 calls .trim() on any truthy value, so other types throw upstream.
    if not js_truthy(value):
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field}.trim is not a function")
    return js_trim(value) or None


def identity_ref(account: Account) -> Ref:
    """toAccountIdentityRef: trimmed accountId, trimmed lowercase email, trimmed refresh token."""
    account_id = _identity_key(account.get("accountId"), "accountId")
    email = _identity_key(account.get("email"), "email")
    return account_id, email.lower() if email else None, _identity_key(account.get("refreshToken"), "refreshToken")


def _selection_ref(raw_accounts: list, index: int) -> Ref:
    """extractActiveAccountRef: the identity of a raw row, reading string fields only."""
    row = raw_accounts[index] if index < len(raw_accounts) else None
    if not isinstance(row, dict):
        return (None, None, None)
    return identity_ref({key: row.get(key) if isinstance(row.get(key), str) else None
                 for key in ("accountId", "email", "refreshToken")})


def _or_zero(value: object) -> object:
    return value if js_truthy(value) else 0


def _newer(current: Account, candidate: Account) -> bool:
    """selectNewestAccount (account-match-utils.js:1-13): higher lastUsed, then higher addedAt, then later."""
    current_used, candidate_used = _or_zero(current.get("lastUsed")), _or_zero(candidate.get("lastUsed"))
    if js_less_than(current_used, candidate_used):
        return True
    if js_less_than(candidate_used, current_used):
        return False
    return js_less_than(_or_zero(candidate.get("addedAt")), _or_zero(current.get("addedAt"))) is False


def clamp_index(index: float, length: int) -> int:
    """clampIndex (record-utils.js:4-13): truncate, NaN to 0, clamp to the list, 0 when empty."""
    if length <= 0 or math.isnan(index):
        return 0
    if math.isinf(index):
        return length - 1 if index > 0 else 0
    return max(0, min(math.trunc(index), length - 1))


# Dedupe: one pass matches each row against the survivors through four identity tiers.
# Upstream answers "newest survivor" with a lazy max-heap whose comparator uses JS
# subtraction; with non-numeric lastUsed/addedAt the answer depends on the heap's
# mechanics, so the heap is ported as is (storage.js:1031-1123).
_Entry = tuple[int, object, object]  # (slot, lastUsed || 0, addedAt || 0)


def _compare(a: _Entry, b: _Entry) -> float:
    for left, right in ((a[1], b[1]), (a[2], b[2])):
        if not js_strict_equal(left, right):
            return js_to_number(left) - js_to_number(right)
    return a[0] - b[0]


class _NewestIndex:
    def __init__(self) -> None:
        self.live: dict[int, _Entry] = {}
        self.heap: list[_Entry] = []

    def __len__(self) -> int:
        return len(self.live)

    def set(self, index: int, account: Account) -> None:
        entry = (index, _or_zero(account.get("lastUsed")), _or_zero(account.get("addedAt")))
        self.live[index] = entry
        heap, slot = self.heap, len(self.heap)
        heap.append(entry)
        while slot > 0:
            parent = (slot - 1) >> 1
            if _compare(heap[parent], entry) >= 0:
                break
            heap[slot] = heap[parent]
            slot = parent
        heap[slot] = entry

    def delete(self, index: int) -> None:
        self.live.pop(index, None)

    def newest(self) -> int | None:
        heap = self.heap
        while heap:
            if self.live.get(heap[0][0]) is heap[0]:
                return heap[0][0]
            last = heap.pop()
            if not heap:
                break
            heap[0], slot = last, 0
            while True:
                left, right, best = slot * 2 + 1, slot * 2 + 2, slot
                if left < len(heap) and _compare(heap[left], heap[best]) > 0:
                    best = left
                if right < len(heap) and _compare(heap[right], heap[best]) > 0:
                    best = right
                if best == slot:
                    break
                heap[slot], heap[best] = heap[best], heap[slot]
                slot = best
        return None


def _bump(counts: dict[str, int], key: str | None, delta: int) -> None:
    if key:
        total = counts.get(key, 0) + delta
        if total > 0:
            counts[key] = total
        else:
            counts.pop(key, None)


def _dedupe_pass(accounts: list[Account]) -> list[Account]:
    """deduplicateAccountsByIdentityPass (storage.js:1149-1310)."""
    survivors: list[Account] = []
    refs: list[Ref] = []
    composite: dict[tuple[str, str], _NewestIndex] = {}
    by_email: dict[str, tuple[_NewestIndex, dict[str, int]]] = {}
    by_token: dict[str, tuple[_NewestIndex, dict[str, int], dict[str, int]]] = {}
    id_owners: dict[str, set[int]] = {}

    def add(index: int, account: Account, ref: Ref) -> None:
        account_id, email, token = ref
        if account_id and email:
            composite.setdefault((account_id, email), _NewestIndex()).set(index, account)
        if email is not None:
            newest, ids = by_email.setdefault(email, (_NewestIndex(), {}))
            newest.set(index, account)
            _bump(ids, account_id, 1)
        if token is not None:
            newest, ids, emails = by_token.setdefault(token, (_NewestIndex(), {}, {}))
            newest.set(index, account)
            _bump(ids, account_id, 1)
            _bump(emails, email, 1)
        if account_id is not None:
            id_owners.setdefault(account_id, set()).add(index)

    def remove(index: int, ref: Ref) -> None:
        account_id, email, token = ref
        if account_id and email and (account_id, email) in composite:
            composite[account_id, email].delete(index)
        if email is not None and email in by_email:
            by_email[email][0].delete(index)
            _bump(by_email[email][1], account_id, -1)
        if token is not None and token in by_token:
            by_token[token][0].delete(index)
            _bump(by_token[token][1], account_id, -1)
            _bump(by_token[token][2], email, -1)
        if account_id is not None and account_id in id_owners:
            id_owners[account_id].discard(index)

    for account in accounts:
        ref = account_id, email, token = identity_ref(account)
        existing = None
        if account_id and email and (account_id, email) in composite:
            existing = composite[account_id, email].newest()
        # Tier 2: email, unless the email's owners plus the candidate carry 2+ accountIds.
        if existing is None and email and email in by_email and len(by_email[email][0]) > 0:
            newest, ids = by_email[email]
            if len(ids) + (1 if account_id and account_id not in ids else 0) <= 1:
                existing = newest.newest()
        # Tier 3: refresh token, unless an owner's accountId or email conflicts, or the
        # candidate carries only a token and the token has several owners.
        if existing is None and token and token in by_token and len(by_token[token][0]) > 0:
            newest, ids, emails = by_token[token]
            id_conflict = account_id is not None and (len(ids) > 1 or (len(ids) == 1 and account_id not in ids))
            email_conflict = email is not None and (len(emails) > 1 or (len(emails) == 1 and email not in emails))
            ambiguous = account_id is None and email is None and len(newest) > 1
            if not (id_conflict or email_conflict or ambiguous):
                existing = newest.newest()
        # Tier 4: the accountId's only owner, if its email doesn't conflict (needs a candidate email).
        if existing is None and account_id and email and len(id_owners.get(account_id, ())) == 1:
            only = next(iter(id_owners[account_id]))
            if refs[only][1] is None or refs[only][1] == email:
                existing = only
        if existing is None:
            add(len(survivors), account, ref)
            survivors.append(account)
            refs.append(ref)
        elif _newer(survivors[existing], account):
            previous, survivors[existing], refs[existing] = refs[existing], account, ref
            remove(existing, previous)
            add(existing, account, ref)
    return survivors


def deduplicate(accounts: list[Account]) -> list[Account]:
    """Repeat dedupe passes until nothing merges; a merge can expose a match in another tier."""
    current = _dedupe_pass(accounts)
    while True:
        following = _dedupe_pass(current)
        if len(following) == len(current):
            return following
        current = following


# Selection remapping uses upstream's linear matcher (findMatchingAccountIndex, storage.js:885-998)
# with allowUniqueAccountIdFallbackWithoutEmail, not the dedupe tiers above.
def _newest_matching(accounts: list[Account], refs: list[Ref], matches: Callable[[Ref], bool]) -> int | None:
    found = None
    for index, account in enumerate(accounts):
        if matches(refs[index]) and (found is None or _newer(accounts[found], account)):
            found = index
    return found


def find_matching_index(accounts: list[Account], refs: list[Ref], candidate: Ref) -> int | None:
    account_id, email, token = candidate
    if account_id and email:
        found = _newest_matching(accounts, refs, lambda ref: ref[0] == account_id and ref[1] == email)
        if found is not None:
            return found
    if email:
        owner_ids = [ref[0] for ref in refs if ref[1] == email]
        if owner_ids and len({value for value in (account_id, *owner_ids) if value}) <= 1:
            return _newest_matching(accounts, refs, lambda ref: ref[1] == email)
    if token:
        found = None
        for index, ref in enumerate(refs):
            if ref[2] != token:
                continue
            if (account_id and ref[0] and ref[0] != account_id) or (email and ref[1] and ref[1] != email):
                found = None
                break
            if found is not None and not account_id and not email:
                found = None
                break
            if found is None or _newer(accounts[found], accounts[index]):
                found = index
        if found is not None:
            return found
    if account_id:
        owners = [index for index, ref in enumerate(refs) if ref[0] == account_id]
        if len(owners) == 1 and not (refs[owners[0]][1] and email and refs[owners[0]][1] != email):
            return owners[0]
    return None


def _resolve_selection(accounts: list[Account], refs: list[Ref], candidate: Ref, fallback: float) -> int:
    """resolveAccountSelectionIndex: follow the selected row by identity, else clamp the raw index."""
    if not accounts:
        return 0
    account_id, email, token = candidate
    found = find_matching_index(accounts, refs, identity_ref({"accountId": account_id, "email": email, "refreshToken": token}))
    return found if found is not None else clamp_index(fallback, len(accounts))


def _migrate_v1(v1: dict) -> dict:
    """migrateV1ToV3 (storage/migrations.js:14-57)."""
    now = time.time_ns() // 1_000_000
    accounts = []
    for account in v1["accounts"]:
        # Upstream keeps arrays here too, but they have no refreshToken and are dropped next.
        if not isinstance(account, dict):
            continue
        existing = account.get("rateLimitResetTimes")
        resets = {family: value for family, value in existing.items() if is_number(value)} if isinstance(existing, dict) else {}
        legacy = account.get("rateLimitResetTime")
        if is_number(legacy) and legacy > now:
            for family in MODEL_FAMILIES:
                resets.setdefault(family, legacy)
        row = {key: value for key, value in account.items() if key not in ("rateLimitResetTime", "rateLimitResetTimes")}
        if resets:
            row["rateLimitResetTimes"] = resets
        accounts.append(row)
    raw_by_family = v1.get("activeIndexByFamily")
    raw_by_family = raw_by_family if isinstance(raw_by_family, dict) else {}
    return {
        "version": 3,
        "accounts": accounts,
        "activeIndex": v1.get("activeIndex"),
        "activeIndexByFamily": {family: raw_by_family[family] if is_number(raw_by_family.get(family)) else v1.get("activeIndex")
                                for family in MODEL_FAMILIES},
    }


def _keep_live_invalidation(account: Account) -> Account:
    """Drop authInvalidatedAt and its error code unless the timestamp is a finite number above 0."""
    stamp = account.get("authInvalidatedAt")
    if is_finite_number(stamp) and stamp > 0:
        return account
    return {key: value for key, value in account.items() if key not in _INVALIDATION_KEYS}


def normalize(data: object) -> dict | None:
    """Upstream's view of a parsed pool: None when the shape or version is unknown.

    Raises TypeError, as upstream does, when a row with a refresh token has a truthy
    non-string accountId or email. Rows are not copied unless changed.
    """
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    raw_accounts = data.get("accounts")
    if not (is_number(version) and version in (1, 3)) or not isinstance(raw_accounts, list):
        return None
    active_value = data.get("activeIndex")
    raw_active = clamp_index(active_value if is_finite_number(active_value) else 0, len(raw_accounts))
    base = _migrate_v1(data) if version == 1 else data
    valid = [_keep_live_invalidation(account) for account in base["accounts"]
             if isinstance(account, dict) and isinstance(account.get("refreshToken"), str) and js_trim(account["refreshToken"])]
    accounts = deduplicate(valid)
    refs = [identity_ref(account) for account in accounts]
    result: dict[str, Any] = {
        "version": 3,
        "accounts": accounts,
        "activeIndex": _resolve_selection(accounts, refs, _selection_ref(raw_accounts, raw_active), raw_active),
    }
    raw_by_family = base.get("activeIndexByFamily")
    raw_by_family = raw_by_family if isinstance(raw_by_family, dict) else {}
    by_family = result["activeIndexByFamily"] = {}
    for family in MODEL_FAMILIES:
        value = raw_by_family.get(family)
        raw_index = value if is_finite_number(value) else raw_active
        family_ref = _selection_ref(raw_accounts, clamp_index(raw_index, len(raw_accounts)))
        by_family[family] = _resolve_selection(accounts, refs, family_ref, raw_index)
    # The pin is only range-checked: a pin past the end after dedupe is dropped, not remapped.
    pin = data.get("pinnedAccountIndex")
    if is_finite_number(pin) and 0 <= math.trunc(pin) < len(accounts):
        result["pinnedAccountIndex"] = math.trunc(pin)
    generation = data.get("affinityGeneration")
    if is_safe_integer(generation) and generation >= 0:
        result["affinityGeneration"] = int(generation)
    return result


# Serialization: JSON.stringify(storage, null, 2) (storage/account-save.js:26), no trailing newline.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _quote(text: str) -> str:
    quoted = json.dumps(text, ensure_ascii=False)
    if _SURROGATE.search(quoted):
        # JS strings are UTF-16: adjacent halves form one character, lone halves are escaped.
        quoted = quoted.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
        quoted = _SURROGATE.sub(lambda match: f"\\u{ord(match[0]):04x}", quoted)
    return quoted


def _is_array_index(key: str) -> bool:
    return key.isascii() and key.isdigit() and (key == "0" or key[0] != "0") and int(key) < 2**32 - 1


def _write(value: object, indent: str) -> str:
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if is_number(value):
        if not math.isfinite(js_double(value)):  # type: ignore[arg-type]
            raise ValueError(f"cannot write a non-finite number: {value!r}")
        return js_number(value)  # type: ignore[arg-type]
    if isinstance(value, str):
        return _quote(value)
    inner = indent + "  "
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[\n" + ",\n".join(inner + _write(item, inner) for item in value) + f"\n{indent}]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("pool object keys must be strings")
        # JS objects list array-index keys first, in numeric order.
        keys = sorted((key for key in value if _is_array_index(key)), key=int)
        keys += [key for key in value if not _is_array_index(key)]
        items = [f"{inner}{_quote(key)}: {_write(value[key], inner)}" for key in keys if value[key] is not None]
        return "{\n" + ",\n".join(items) + f"\n{indent}}}" if items else "{}"
    raise TypeError(f"cannot write {type(value).__name__} to the pool")


def serialize(storage: dict) -> str:
    """The pool file text upstream writes for `storage`, except that None-valued keys are omitted.

    Upstream's schema rejects null for optional fields, so null is never written for a key
    (a None list item is written as null, as upstream does).
    """
    return _write(storage, "")
