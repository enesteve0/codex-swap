import {createHash} from "node:crypto";
import type {AccountMetadataV3, AccountStorageV3} from "codex-multi-auth/storage";

export type AccountRef = {id: string; workspace: string};
export type Operation = "switch" | "enable" | "disable" | "remove" | "auto";
export type Health = "Ready" | "Disabled" | "Workspace disabled" | "Needs sign-in" | "Cooling down";
export type Row = {
  ref: AccountRef;
  slot: number;
  email: string;
  workspace: string;
  health: Health;
  enabled: boolean;
};
export type Window = {usedPercent: number; resetAtMs?: number};
export type WindowReading = {usedPercent?: number; resetAtMs?: number; minutes?: number};
export type Quota = {observedAt: number; fiveHour?: Window; weekly?: Window; unavailable?: boolean};
export type Snapshot = {
  accounts: Row[];
  selected: Row | null;
  lastRouted: Row | null;
  mode: "automatic" | "pinned";
  reason: string;
  quotas: Record<string, Quota>;
};

export function clean(text: string): string {
  return text.replace(/[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g, " ").slice(0, 180);
}

function selectedWorkspace(a: AccountMetadataV3) {
  if (a.workspaces?.length) return a.workspaces[a.currentWorkspaceIndex ?? 0];
  return a.accountId ? {id: a.accountId, enabled: true, name: undefined} : undefined;
}

export function ref(a: AccountMetadataV3): AccountRef {
  const workspace = selectedWorkspace(a)?.id ?? "";
  const identity = a.recordId ?? JSON.stringify([a.addedAt, a.accountId, a.email?.toLowerCase()]);
  return {id: createHash("sha256").update(identity).digest("hex"), workspace};
}

export function key(r: AccountRef): string {
  return JSON.stringify([r.id,r.workspace]);
}

export function health(a: AccountMetadataV3, now = Date.now()): Health {
  if (a.enabled === false) return "Disabled";
  const ws = selectedWorkspace(a);
  if (!ws || ws.enabled === false) return "Workspace disabled";
  if (a.authInvalidatedAt) return "Needs sign-in";
  if ((a.coolingDownUntil ?? 0) > now) return "Cooling down";
  return "Ready";
}

export function rows(a: AccountMetadataV3[]): Row[] {
  return a.map((account, i) => {
    const ws = selectedWorkspace(account);
    return {
      ref: ref(account), slot: i+1, email: clean(account.email || "Saved account"),
      workspace: clean(ws?.name || (ws?.id ? `Workspace …${ws.id.slice(-8)}` : "Workspace unavailable")),
      health: health(account), enabled: account.enabled !== false,
    };
  });
}

/**
 * Assign readings to the five-hour and weekly slots by window length. A reading
 * without a length keeps its reported position (primary, then secondary); one whose
 * length matches neither slot is left out rather than mislabeled.
 */
export function placeWindows(readings: Array<WindowReading | undefined>): {fiveHour?: Window; weekly?: Window} {
  const placed: {fiveHour?: Window; weekly?: Window} = {};
  readings.forEach((r, i) => {
    if (!r || typeof r.usedPercent !== "number" || !Number.isFinite(r.usedPercent)) return;
    const m = r.minutes;
    const slot = typeof m !== "number" || !Number.isFinite(m) ? (i === 0 ? "fiveHour" : "weekly")
      : m <= 360 ? "fiveHour" : m >= 8640 ? "weekly" : undefined;
    if (slot && !placed[slot]) placed[slot] = {usedPercent: r.usedPercent, resetAtMs: r.resetAtMs};
  });
  return placed;
}

export function rowLabel(row: Row): string {
  return `#${row.slot} ${row.email} · ${row.workspace}`;
}

export function selectRow(items: Row[], selector: string): Row {
  if (/^[1-9]\d*$/.test(selector)) {
    const row = items.find(r => r.slot === Number(selector));
    if (row) return row;
  } else {
    const hits = items.filter(r => r.email.toLowerCase() === selector.toLowerCase());
    if (hits.length === 1) return hits[0];
    if (hits.length > 1) throw Error("That email has multiple workspaces. Use the account slot from codex-swap list.");
  }
  throw Error("No matching saved account.");
}

export function mutate(input: AccountStorageV3 | null, operation: Operation, target?: AccountRef): AccountStorageV3 {
  if (!input) throw Error("There are no saved accounts. Use Add account first.");
  const next = structuredClone(input);
  if (operation === "auto") {
    delete next.pinnedAccountIndex;
  } else {
    const hits = next.accounts.map((a,i) => ({key:key(ref(a)),i}))
      .filter(a => target && a.key === key(target));
    if (hits.length !== 1) throw Error("The selected account or workspace has changed. Reopen the account list.");
    const i = hits[0].i, account = next.accounts[i];
    if (operation === "switch") {
      if (health(account) !== "Ready") throw Error("That account is unavailable. Check its login or enable it first.");
      next.pinnedAccountIndex = i;
      next.activeIndex = i;
      // Like the manager's own switch: a manual pin asks for a fresh upstream attempt.
      delete account.rateLimitResetTimes;
      for (const family of Object.keys(next.activeIndexByFamily ?? {}) as (keyof NonNullable<AccountStorageV3["activeIndexByFamily"]>)[]) {
        next.activeIndexByFamily![family] = i;
      }
    } else if (operation === "remove") {
      next.accounts.splice(i,1);
      const remap = (slot: number) => slot === i ? undefined : slot > i ? slot-1 : slot;
      next.activeIndex = remap(next.activeIndex) ?? Math.max(0,next.accounts.findIndex(a=>a.enabled!==false));
      if (next.pinnedAccountIndex !== undefined) next.pinnedAccountIndex = remap(next.pinnedAccountIndex);
      for (const family of Object.keys(next.activeIndexByFamily ?? {}) as (keyof NonNullable<AccountStorageV3["activeIndexByFamily"]>)[]) {
        const slot = next.activeIndexByFamily![family];
        if (slot !== undefined) next.activeIndexByFamily![family] = remap(slot) ?? next.activeIndex;
      }
    } else {
      account.enabled = operation === "enable";
      if (operation === "disable" && next.pinnedAccountIndex === i) delete next.pinnedAccountIndex;
    }
  }
  const gen = next.affinityGeneration ?? 0;
  if (!Number.isSafeInteger(gen) || gen >= Number.MAX_SAFE_INTEGER) throw Error("Account selection state is invalid.");
  next.affinityGeneration = gen + 1;
  return next;
}
