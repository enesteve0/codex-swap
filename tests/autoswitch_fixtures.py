"""Shared fixtures for the auto-switch engine tests: a fake clock, fixture accounts, usage readings
seeded straight into the usage store, and an engine harness with fake usage requests and a fake
token refresh. Synthetic labels and tokens only."""
from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from codex_swap import data_paths
from codex_swap.autoswitch import AutoSwitchEngine, AutoSwitchEvent, NoSwitchEvent, SwitchEvent
from codex_swap.autoswitch_pool import PoolSource
from codex_swap.fsutil import read_text_with_retry
from codex_swap.model import Quota, Window, key, ref
from codex_swap.pool import paths, store
from codex_swap.settings import AutoSwitchSettings
from codex_swap.usage import FetchOutcome
from codex_swap.usage_store import UsageStore

CLAIM = "https://api.openai.com/auth"
FAR_MS = 4_102_444_800_000  # 2100-01-01
T0 = 1_900_000_000.0  # the fake clock's start (2030)


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def jwt(payload: dict) -> str:
    return "eyJhbGciOiJub25lIn0." + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode() + ".sig"


def account(name: str, **extra: Any) -> dict[str, Any]:
    """A pool row whose token names a user, so the usage store would read it."""
    workspace = f"ws-{name}"
    return {"accountId": workspace, "recordId": f"fixture-{name}", "email": f"{name}@example.test",
            "accessToken": jwt({CLAIM: {"chatgpt_user_id": f"user-{name}", "chatgpt_account_id": workspace}}),
            "refreshToken": f"refresh-{name}", "expiresAt": FAR_MS, "addedAt": 1, "lastUsed": 0, "enabled": True,
            "workspaces": [{"id": workspace, "name": name.upper(), "enabled": True}], **extra}


def keyof(name: str, **extra: Any) -> str:
    return key(ref(account(name, **extra)))


def write_pool(names: str | list[dict[str, Any]] = "abc", **selection: Any) -> None:
    rows = [account(n) for n in names] if isinstance(names, str) else names
    store.transaction(lambda _: {"version": 3, "accounts": rows, "activeIndex": 0, "affinityGeneration": 5,
                                 "activeIndexByFamily": {"codex": 0, "gpt-5.2": 0}, **selection})


def pool() -> dict[str, Any]:
    found = store.read_pool()
    assert found is not None
    return found


def pool_bytes() -> bytes:
    return Path(paths.pool_path()).read_bytes()


def name_at(saved: dict[str, Any], slot: object) -> str | None:
    if not isinstance(slot, int) or isinstance(slot, bool):
        return None
    return saved["accounts"][slot]["accountId"].removeprefix("ws-")


def pinned_name() -> str | None:
    saved = pool()
    return name_at(saved, saved.get("pinnedAccountIndex"))


@dataclass
class Reading:
    five: float | None = None
    weekly: float | None = None
    five_reset: float = 3600.0  # seconds after the clock
    weekly_reset: float = 3 * 86400.0
    age: float = 30.0
    next_poll: float = 300.0


def seed(clock: Clock, readings: dict[str, Reading | tuple[float | None, float | None]]) -> None:
    """Store a fresh reading per account (by name), not due for another request. Replaces the
    usage cache, so every step of a scenario states the readings it runs on."""
    rows: dict[str, Any] = {}
    now = clock()
    for name, value in readings.items():
        reading = value if isinstance(value, Reading) else Reading(*value)
        good: dict[str, Any] = {}
        if reading.five is not None:
            good["fiveHour"] = {"usedPercent": reading.five, "resetAtMs": (now + reading.five_reset) * 1000,
                                "lengthSeconds": 18000}
        if reading.weekly is not None:
            good["weekly"] = {"usedPercent": reading.weekly, "resetAtMs": (now + reading.weekly_reset) * 1000,
                              "lengthSeconds": 604800}
        rows[keyof(name)] = {"lastGood": good, "fetchedAt": now - reading.age, "lastAttemptAt": now - reading.age,
                             "nextPollAt": now + reading.next_poll, "pollIntervalS": 300.0}
    path = data_paths.usage_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": rows}))


# Every engine a test built, so a fixture can stop them all even when the test fails mid-way.
STARTED: list[AutoSwitchEngine] = []


def stop_all_engines() -> None:
    while STARTED:
        STARTED.pop().stop(wait=True, timeout=15)


@dataclass
class Harness:
    """An engine over the fixture pool: a fake clock, a fake usage fetcher (every request fails
    with an HTTP 500 unless ``replies`` names a reading), a fake refresh, and recorded events."""

    clock: Clock = field(default_factory=Clock)
    settings: AutoSwitchSettings = field(default_factory=AutoSwitchSettings)
    dry_run: bool = False
    freshen: Callable[..., Any] | None = None
    alive: Callable[[int], bool] | None = None
    events: list[AutoSwitchEvent] = field(default_factory=list)
    # Account name -> the reading the fake usage endpoint answers with, or a failed request's outcome.
    replies: dict[str, Reading | FetchOutcome] = field(default_factory=dict)
    fetched: list[str] = field(default_factory=list)
    # (account name, access token) per usage request, so a test sees which credential a read used.
    tokens: list[tuple[str, str]] = field(default_factory=list)
    freshened: list[str] = field(default_factory=list)
    on_event: Callable[[AutoSwitchEvent], None] | None = None
    live_sessions: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        def fetch(accounts: list[dict], cancel: threading.Event, **_: Any) -> dict[str, FetchOutcome]:
            names = [row["accountId"].removeprefix("ws-") for row in accounts]
            with self.lock:
                self.fetched.extend(names)
                self.tokens.extend((name, row["accessToken"]) for name, row in zip(names, accounts))
            return {key(ref(row)): self._reply(name) for name, row in zip(names, accounts)}

        def freshen(row: dict, **_: Any) -> dict:
            with self.lock:
                self.freshened.append(row["accountId"].removeprefix("ws-"))
            return row

        self.source = PoolSource(usage_store=UsageStore(clock=self.clock), fetch=fetch,
                                 freshen=self.freshen or freshen, clock=self.clock,
                                 live_sessions=lambda: list(self.live_sessions))
        options: dict[str, Any] = {"dry_run": self.dry_run, "clock": self.clock}
        if self.alive is not None:
            options["alive"] = self.alive
        self.engine = AutoSwitchEngine(self.source, self.settings, self._record, **options)
        STARTED.append(self.engine)

    def _reply(self, name: str) -> FetchOutcome:
        reading = self.replies.get(name)
        if reading is None:
            return FetchOutcome(error="http-500")
        if isinstance(reading, FetchOutcome):
            return reading
        now = self.clock()
        five = None if reading.five is None else Window(reading.five, (now + reading.five_reset) * 1000, 18000)
        weekly = None if reading.weekly is None else Window(reading.weekly, (now + reading.weekly_reset) * 1000, 604800)
        return FetchOutcome(quota=Quota(observed_at=now * 1000, five_hour=five, weekly=weekly))

    def _record(self, event: AutoSwitchEvent) -> None:
        with self.lock:
            self.events.append(event)
        if self.on_event is not None:
            self.on_event(event)

    def tick(self) -> Any:
        return self.engine.tick()

    def kinds(self) -> list[str]:
        return [event.kind for event in self.events]

    def reasons(self) -> list[str]:
        return [event.reason for event in self.events if isinstance(event, NoSwitchEvent)]

    def switches(self) -> list[SwitchEvent]:
        return [event for event in self.events if isinstance(event, SwitchEvent)]

    def last(self, kind: str) -> AutoSwitchEvent:
        return [event for event in self.events if event.kind == kind][-1]


def state() -> dict[str, Any]:
    path = data_paths.autoswitch_state_path()
    return json.loads(read_text_with_retry(path)) if path.exists() else {}
