// Test oracle driver. Runs one operation of the pinned codex-multi-auth release and prints JSON.
// Usage: node driver.mjs < {"op": "...", ...}. Only tests/oracle.py calls this, with a temporary
// HOME, CODEX_HOME and CODEX_MULTI_AUTH_DIR, so upstream never touches real account storage.
import {createRequire} from "node:module";
import {dirname, join} from "node:path";
import {pathToFileURL} from "node:url";

const require = createRequire(import.meta.url);
const root = dirname(require.resolve("codex-multi-auth/package.json"));
const lib = (path) => import(pathToFileURL(join(root, "dist/lib", path)).href);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function storage() {
  const s = await lib("storage.js");
  s.setStoragePath(null);
  return s;
}

const ops = {
  async version() {
    return {version: require("codex-multi-auth/package.json").version};
  },
  async record_id({account}) {
    const m = await lib("storage/record-identity.js");
    return {derived: m.deriveAccountRecordId(account), resolved: m.resolveAccountRecordId(account)};
  },
  async paths() {
    const m = await lib("runtime-paths.js");
    const s = await storage();
    return {multiAuthDir: m.getCodexMultiAuthDir(), codexHome: m.getCodexHomeDir(), storagePath: s.getStoragePath()};
  },
  async normalize({data}) {
    const s = await storage();
    return {result: s.normalizeAccountStorage(data) ?? null};
  },
  async load() {
    const s = await storage();
    return {result: (await s.loadAccounts()) ?? null};
  },
  async save({data}) {
    const s = await storage();
    await s.saveAccounts(data);
    return {saved: true};
  },
  // Each transaction re-reads the pool under the shared lock and bumps affinityGeneration once.
  async increment({times}) {
    const s = await storage();
    for (let i = 0; i < times; i++) {
      await s.withAccountStorageTransaction(async (current, persist) => {
        const next = structuredClone(current);
        next.affinityGeneration = (next.affinityGeneration ?? 0) + 1;
        await persist(next);
      });
    }
    return {done: times};
  },
  // Holds the pool lock for `ms`, announcing it on stdout so the caller can contend for it.
  async hold({ms}) {
    const s = await storage();
    await s.withAccountStorageTransaction(async () => {
      process.stdout.write("LOCKED\n");
      await sleep(ms);
    });
    return {released: true};
  },
  // Like increment, but pauses `gapMs` between transactions so another writer can get the lock.
  async increment_paced({times, gapMs}) {
    const s = await storage();
    for (let i = 0; i < times; i++) {
      await s.withAccountStorageTransaction(async (current, persist) => {
        const next = structuredClone(current);
        next.affinityGeneration = (next.affinityGeneration ?? 0) + 1;
        await persist(next);
      });
      await sleep(gapMs);
    }
    return {done: times};
  },
  // Normalizes many pools in one process. A throw becomes {error} so one bad pool can't end the batch.
  // The results travel as an ASCII-only JSON string: the caller splits stdout with Python's
  // splitlines, which also breaks lines at U+0085, U+2028 and U+2029.
  async normalize_many({items}) {
    const s = await storage();
    const results = items.map((data) => {
      try {
        return {result: s.normalizeAccountStorage(data) ?? null};
      } catch (error) {
        return {error: error.name, message: error.message};
      }
    });
    return {json: JSON.stringify(results).replace(/[\u007f-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`)};
  },
};

// Sign-in (src/codex_swap/auth). Each op runs upstream's own helpers; the only copied code is
// the post-sign-in glue of runAuthLoginFlow, which upstream does not export.
const fixedNow = (now) => {
  const real = Date.now;
  Date.now = () => now;
  return () => { Date.now = real; };
};
Object.assign(ops, {
  // A real authorization flow: Python rebuilds the URL from the verifier and state upstream chose.
  async auth_authorize({forceNewLogin}) {
    const m = await lib("auth/auth.js");
    const flow = await m.createAuthorizationFlow({forceNewLogin});
    return {verifier: flow.pkce.verifier, challenge: flow.pkce.challenge, state: flow.state, url: flow.url};
  },
  async auth_parse_inputs({inputs, expectedState}) {
    const auth = await lib("auth/auth.js");
    const manual = await lib("codex-manager/manual-callback.js");
    return {results: inputs.map((input) => ({
      parsed: auth.parseAuthorizationInput(input),
      classified: manual.classifyManualCallbackInput(input, expectedState),
    }))};
  },
  // Claims, workspace candidates, the picker's offer, and resolveAccountSelection for token pairs.
  async auth_claims({pairs}) {
    const auth = await lib("auth/auth.js");
    const t = await lib("auth/token-utils.js");
    const oauth = await lib("codex-manager/login-oauth.js");
    const choice = await lib("codex-manager/login-workspace-choice.js");
    const results = [];
    for (const {access, idToken, target, org} of pairs) {
      const candidates = t.getAccountIdCandidates(access, idToken);
      let offered = null;
      await choice.chooseLoginWorkspace(candidates, {
        interactive: true,
        select: async (items) => { offered = items.map((item) => item.value); return null; },
      });
      const {access: _a, idToken: _i, refresh: _r, expires: _e, ...selection} =
        oauth.resolveAccountSelection({access, idToken, refresh: "r", expires: 1}, org ?? undefined, target ?? undefined);
      results.push({
        decodedAccess: access ? auth.decodeJWT(access) : null,
        decodedId: idToken ? auth.decodeJWT(idToken) : null,
        accountId: t.extractAccountId(access) ?? null,
        email: t.extractAccountEmail(access, idToken) ?? null,
        candidates,
        best: t.selectBestAccountCandidate(candidates) ?? null,
        personal: candidates.map((c) => t.isPersonalAccountCandidate(c)),
        offered,
        selection,
      });
    }
    return {results};
  },
  // exchangeAuthorizationCode against canned token-endpoint responses, recording its request.
  async auth_exchange({responses, now}) {
    const auth = await lib("auth/auth.js");
    const restore = fixedNow(now);
    const results = [];
    try {
      for (const {status, body} of responses) {
        let request = null;
        globalThis.fetch = async (url, init) => {
          request = {url: String(url), method: init.method, headers: init.headers, body: String(init.body)};
          return new Response(body, {status});
        };
        try {
          results.push({result: await auth.exchangeAuthorizationCode("the code", "the-verifier"), request});
        } catch (error) {
          results.push({error: error.name, request});
        }
      }
    } finally {
      restore();
    }
    return {results};
  },
  async auth_accounts_check({payloads}) {
    const m = await lib("auth/account-access.js");
    return {results: payloads.map((payload) => m.parseAuthorizedAccounts(payload))};
  },
  // `login --preserve-selection [--account <slot>]` after a successful OAuth exchange, per scenario:
  // writes `poolText` (or no file), runs login-flow.js:247-458 with upstream's helpers, and returns
  // the resulting pool file. `authorized` is the accounts/check payload, or null when that call fails.
  async auth_login_many({scenarios}) {
    const s = await storage();
    const {readdirSync, readFileSync, rmSync, writeFileSync} = await import("node:fs");
    const {basename, dirname, join: joinPath} = await import("node:path");
    const flow = await lib("codex-manager/login-flow.js");
    const oauth = await lib("codex-manager/login-oauth.js");
    const choice = await lib("codex-manager/login-workspace-choice.js");
    const access = await lib("auth/account-access.js");
    const t = await lib("auth/token-utils.js");
    const orgs = await lib("auth/org-override.js");
    const ids = await lib("storage/record-identity.js");
    const path = s.getStoragePath();
    const read = () => { try { return readFileSync(path, "utf8"); } catch { return null; } };
    const results = [];
    for (const sc of scenarios) {
      // Start clean: a leftover backup or journal from the previous scenario could be recovered.
      for (const name of readdirSync(dirname(path))) {
        if (name.startsWith(basename(path))) rmSync(joinPath(dirname(path), name), {force: true, recursive: true});
      }
      if (sc.poolText !== null) writeFileSync(path, sc.poolText);
      if (sc.envOrg) process.env.CODEX_AUTH_ACCOUNT_ID = sc.envOrg;
      else delete process.env.CODEX_AUTH_ACCOUNT_ID;
      const restore = fixedNow(sc.now);
      try {
        const storage = await s.loadAccounts();
        const expectedAccount = sc.slot ? (storage ? flow.resolveLoginAccountTarget(storage, String(sc.slot)) : null) : undefined;
        if (sc.slot && !expectedAccount) throw Error("missing target");
        const expectedAccountIndex = expectedAccount && storage ? storage.accounts.indexOf(expectedAccount) : -1;
        const tokenResult = {type: "success", ...sc.tokens, multiAccount: true};
        const workspaceOverride = expectedAccount || orgs.resolveOrgOverride(undefined)
          ? undefined
          : await choice.chooseLoginWorkspace(t.getAccountIdCandidates(tokenResult.access, tokenResult.idToken),
            {interactive: true, select: async () => sc.choice});
        if (workspaceOverride === null) {
          results.push({cancelled: true, text: read()});
          continue;
        }
        let resolved = oauth.resolveAccountSelection(tokenResult, workspaceOverride, expectedAccount?.accountId);
        if (!expectedAccount && resolved.accountIdOverride) {
          const authorized = sc.authorized === null ? null : access.parseAuthorizedAccounts(sc.authorized);
          const constrained = access.applyAuthorizedAccountConstraint(resolved, authorized);
          if (constrained.result?.changed) {
            if (resolved.accountIdSource === "manual") {
              resolved = {...resolved, codexCliMirror: {forAccountId: resolved.accountIdOverride, accountId: constrained.result.accountId}};
            } else {
              resolved = {...constrained.selection, codexCliMirror: null};
            }
          } else if (authorized?.accountIds.includes(resolved.accountIdOverride.trim())) {
            resolved = {...resolved, codexCliMirror: null};
          }
        }
        // A router may rewrite the pool while the user signs in.
        if (sc.poolTextAtWrite) writeFileSync(path, sc.poolTextAtWrite);
        const persisted = await oauth.persistAccountPool([resolved], false, {
          preserveSelection: true,
          expectedAccount: expectedAccount ?? undefined,
          expectedAccountIndex: expectedAccountIndex >= 0 ? expectedAccountIndex : undefined,
        });
        const text = read();
        results.push({
          text,
          outcome: persisted?.outcome ?? null,
          accountIndex: persisted?.accountIndex ?? null,
          accountEnabled: persisted?.accountEnabled ?? null,
          recordIds: JSON.parse(text).accounts.map((account) => ids.resolveAccountRecordId(account)),
        });
      } catch (error) {
        results.push({error: error.name, message: error.message, text: read()});
      } finally {
        restore();
      }
    }
    return {results};
  },
});

// Token refresh (src/codex_swap/auth/refresh.py). Upstream's own TOKEN_URL is fixed to
// auth.openai.com, so its fetch seam (request/proxy-fetch.js setProxyFetchImpl) sends that exact
// URL to the test's local fake endpoint and refuses every other URL: nothing reaches OpenAI.
{
  const {createHash} = await import("node:crypto");
  const fs = await import("node:fs");
  const {basename, dirname, join: joinPath} = await import("node:path");
  const redirectTokenEndpoint = async (fakeBase) => {
    const auth = await lib("auth/auth.js");
    const proxyFetch = await lib("request/proxy-fetch.js");
    proxyFetch.setProxyFetchImpl(async (input, init) => {
      const url = typeof input === "string" ? input : String(input?.url ?? input);
      if (url !== auth.TOKEN_URL) throw Error(`oracle refused a request to ${url}`);
      return fetch(`${fakeBase}/oauth/token`, init);
    });
  };
  const leaseDir = async () => {
    const m = await lib("runtime-paths.js");
    return (process.env.CODEX_AUTH_REFRESH_LEASE_DIR ?? "").trim() || joinPath(m.getCodexMultiAuthDir(), "refresh-leases");
  };
  const clearPoolFiles = (path) => {
    fs.mkdirSync(dirname(path), {recursive: true});
    for (const name of fs.readdirSync(dirname(path))) {
      if (name.startsWith(basename(path))) fs.rmSync(joinPath(dirname(path), name), {force: true, recursive: true});
    }
  };
  const readText = (path) => { try { return fs.readFileSync(path, "utf8"); } catch { return null; } };
  Object.assign(ops, {
    // RefreshQueue.refresh(token) with the real lease (refresh-queue.js + refresh-lease.js) and
    // the real refreshAccessToken. `lockAtStart` says whether another holder's lock already existed.
    async refresh_queue({token, fakeBase}) {
      await redirectTokenEndpoint(fakeBase);
      const {RefreshQueue} = await lib("refresh-queue.js");
      const {RefreshLeaseCoordinator} = await lib("refresh-lease.js");
      const hash = createHash("sha256").update(token).digest("hex");
      const lockAtStart = fs.existsSync(joinPath(await leaseDir(), `${hash}.lock`));
      process.stdout.write("READY\n");
      const started = Date.now();
      const result = await new RefreshQueue(30_000, RefreshLeaseCoordinator.fromEnvironment()).refresh(token);
      return {result, elapsedMs: Date.now() - started, lockAtStart};
    },
    // ensureFreshAccessToken (rotation-token-refresh.js) on a freshly loaded AccountManager per
    // scenario, as the router calls it, then the pool file it left (debounced saves flushed).
    async refresh_ensure_many({scenarios, fakeBase}) {
      await redirectTokenEndpoint(fakeBase);
      const s = await storage();
      const {AccountManager} = await lib("accounts.js");
      const {ensureFreshAccessToken} = await lib("runtime/rotation-token-refresh.js");
      const {resetRefreshQueue} = await lib("refresh-queue.js");
      const path = s.getStoragePath();
      const results = [];
      for (const sc of scenarios) {
        clearPoolFiles(path);
        fs.rmSync(await leaseDir(), {force: true, recursive: true});
        resetRefreshQueue();
        fs.writeFileSync(path, sc.poolText);
        const restore = fixedNow(sc.now);
        try {
          const manager = await AccountManager.loadFromDisk();
          const fresh = await ensureFreshAccessToken({
            accountManager: manager, account: manager.getAccountByIndex(sc.index), family: "codex", model: null,
            now: sc.now, tokenRefreshSkewMs: 60_000, tokenInvalidationCooldownMs: 300_000,
          });
          await manager.flushPendingSave();
          results.push({ok: fresh.ok, invalidated: fresh.invalidated ?? null, retryable: fresh.retryable ?? null,
            accessToken: fresh.accessToken ?? null, text: readText(path)});
        } catch (error) {
          results.push({error: error.name, message: error.message, text: readText(path)});
        } finally {
          restore();
        }
      }
      return {results};
    },
    // recordPendingAuth per case on a given journal (or none), returning the journal afterwards.
    async pending_record_many({cases}) {
      const s = await storage();
      const pending = await lib("storage/pending-auth.js");
      const path = s.getStoragePath();
      const journal = pending.getPendingAuthPath(path);
      const results = [];
      for (const c of cases) {
        clearPoolFiles(path);
        if (c.journalText !== null) fs.writeFileSync(journal, c.journalText);
        if (c.resetMarker) fs.writeFileSync(`${path}.reset-intent`, "");
        try {
          await pending.recordPendingAuth(path, c.auth);
          results.push({text: readText(journal)});
        } catch (error) {
          results.push({error: error.code ?? error.name, text: readText(journal)});
        }
      }
      return {results};
    },
    // syncNativeLogin (runtime/native-login-sync.js) per scenario, given the pool as the
    // runtime reader passes it (pending credentials applied) and the real auth.json file.
    async native_sync_many({scenarios}) {
      const s = await storage();
      const {syncNativeLogin} = await lib("runtime/native-login-sync.js");
      const {getCodexCliAuthPath} = await lib("codex-cli/state.js");
      const path = s.getStoragePath();
      const results = [];
      for (const sc of scenarios) {
        clearPoolFiles(path);
        fs.writeFileSync(path, sc.poolText);
        if (sc.pendingText) fs.writeFileSync(`${path}.pending-auth.json`, sc.pendingText);
        fs.rmSync(getCodexCliAuthPath(), {force: true});
        if (sc.authText !== null) fs.writeFileSync(getCodexCliAuthPath(), sc.authText);
        try {
          const adopted = await syncNativeLogin(await s.loadAccounts());
          results.push({adopted, text: readText(path)});
        } catch (error) {
          results.push({error: error.name, message: error.message, text: readText(path)});
        }
      }
      return {results};
    },
  });
}

// Router rules (src/codex_swap/proxy): upstream's own rate-limit bookkeeping and rejection
// parsers, with Date.now fixed per case.
Object.assign(ops, {
  // A confirmed quota 429 as runtime-rotation-proxy.js records it: the family upstream derives
  // from the request's model, markRateLimitedWithReason(..., "quota", model, scope, {workspaceId}),
  // then the skip reason the next selection sees for `checkModel` at `checkAt`.
  async proxy_rate_limits({cases}) {
    const {AccountManager} = await lib("accounts.js");
    const {getModelFamily} = await lib("prompts/codex.js");
    const results = [];
    for (const {account, model, retryAfterMs, workspaceId, now, checkModel, checkAt} of cases) {
      const family = getModelFamily(model);
      let restore = fixedNow(now);
      let manager, live, times, reason;
      try {
        manager = new AccountManager(undefined, {version: 3, accounts: [account], activeIndex: 0});
        live = manager.getAccountByIndex(0);
        if (retryAfterMs !== null) {
          manager.markRateLimitedWithReason(live, retryAfterMs, family, "quota", model, "scope", {workspaceId});
        }
        times = {...live.rateLimitResetTimes};
      } finally {
        restore();
      }
      restore = fixedNow(checkAt ?? now);
      try {
        reason = manager.getAccountRuntimeSkipReason(0, family, checkModel === undefined ? model : checkModel);
      } finally {
        restore();
      }
      results.push({family, times, reason: reason ?? null});
    }
    return {results};
  },
  // Retry-after, error-code and token-invalidation parsing of upstream rejections.
  async proxy_decisions({cases, now}) {
    const d = await lib("request/rate-limit-decision.js");
    return {results: cases.map(({headers, body}) => ({
      headerMs: d.parseRetryAfterHeaderMs(new Headers(headers), now),
      bodyMs: d.parseRetryAfterBodyMs(body, now),
      code: d.extractErrorCodeFromBody(body),
      invalidation: d.isTokenInvalidationError(body),
      invalidationBody: d.buildTokenInvalidationBody(body),
    }))};
  },
});

// The router's selection cursor: which family a Responses request uses (buildResponsesRequestContext:
// getModelFamily(model ?? CURRENT_CODEX_MODEL)), where AccountManager starts that family's cursor
// from a saved pool, and what buildStorageSnapshot saves after markSwitched(account, "rotation", family).
Object.assign(ops, {
  async proxy_cursor({models, cases}) {
    const {AccountManager} = await lib("accounts.js");
    const {getModelFamily} = await lib("prompts/codex.js");
    const map = await lib("request/helpers/model-map.js");
    const familyOf = (model) => getModelFamily(model ?? map.CURRENT_CODEX_MODEL);
    const results = [];
    for (const {pool, family, servedIndex} of cases) {
      const manager = new AccountManager(undefined, pool);
      const start = manager.currentAccountIndexByFamily[family];
      manager.markSwitched(manager.getAccountByIndex(servedIndex), "rotation", family);
      const saved = manager.buildStorageSnapshot();
      results.push({start, activeIndex: saved.activeIndex, activeIndexByFamily: saved.activeIndexByFamily,
        lastSwitchReasons: saved.accounts.map((account) => account.lastSwitchReason ?? null)});
    }
    return {
      families: models.map(familyOf),
      profileFamilies: [...new Set(Object.values(map.MODEL_PROFILES).map((profile) => profile.promptFamily))],
      mappedFamilies: [...new Set(Object.keys(map.MODEL_MAP).map(familyOf))],
      results,
    };
  },
});

let input = "";
for await (const chunk of process.stdin) input += chunk;
const request = JSON.parse(input);
const op = ops[request.op];
if (!op) throw Error(`Unknown oracle op: ${request.op}`);
process.stdout.write(JSON.stringify(await op(request)) + "\n");
