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

// Pool reorders (src/codex_swap/model.py swap/move): the real codex-multi-auth router
// (startRuntimeRotationProxy) on the fixture pool, in front of a fake chatgpt.com upstream on
// 127.0.0.1. Python drives it one command per stdin line (tests/oracle.py session) and writes the
// pool itself between commands; each command answers with one JSON line. Nothing here selects,
// saves or reconciles for the router: the only additions are observers. Every save the router
// makes is recorded (the manager's own snapshot, the disk state it merged with under the lock,
// and what it wrote), so a test can prove a pre-write manager saved after Python's write, and so
// is every change to its session affinity. `nativeOpenai` selects the app router's mode, and
// `forcedAccountIndex` starts it with upstream's ephemeral per-invocation pin (issue #623), which
// Codex Swap's `coswap run <account>` ports by account identity. `rejections` maps an access token to
// the {status, body} the fake upstream answers every request it presents (a revoked login's 401).
Object.assign(ops, {
  async router_session({nativeOpenai, forcedAccountIndex, rejections}, io) {
    const http = await import("node:http");
    const {AccountManager} = await lib("accounts.js");
    const ids = await lib("storage/record-identity.js");
    const proxyFetch = await lib("request/proxy-fetch.js");
    const {startRuntimeRotationProxy} = await lib("runtime-rotation-proxy.js");
    const {CURRENT_CODEX_MODEL} = await lib("request/helpers/model-map.js");
    const {SessionAffinityStore} = await lib("session-affinity.js");
    const key = "oracle-client-key";
    const selection = (storage) => storage ? {
      order: storage.accounts.map((account) => ids.resolveAccountRecordId(account)),
      pinnedAccountIndex: storage.pinnedAccountIndex ?? null,
      activeIndex: storage.activeIndex ?? null,
      activeIndexByFamily: storage.activeIndexByFamily ?? null,
      affinityGeneration: storage.affinityGeneration ?? null,
    } : null;

    // Observers on the save path. Each wrapper calls the original unchanged.
    const saves = [];
    const managers = new WeakMap();
    const armed = new Set();
    let saving = 0;
    let managerCount = 0;
    const managerId = (manager) => {
      if (!managers.has(manager)) managers.set(manager, ++managerCount);
      return managers.get(manager);
    };
    const {persistSnapshot, saveToDisk, saveToDiskDebounced} = AccountManager.prototype;
    // `saved` is what reached persist; `persisted` turns true once the whole save succeeded.
    AccountManager.prototype.persistSnapshot = async function (current, proposed, persist, ...rest) {
      const entry = {seq: saves.length + 1, manager: managerId(this), disk: selection(current), proposed: selection(proposed),
        saved: null, persisted: false};
      saves.push(entry);
      const result = await persistSnapshot.call(this, current, proposed, (value) => {
        entry.saved = selection(value);
        return persist(value);
      }, ...rest);
      entry.persisted = true;
      return result;
    };
    AccountManager.prototype.saveToDisk = async function (...args) {
      saving += 1;
      try {
        return await saveToDisk.apply(this, args);
      } finally {
        saving -= 1;
      }
    };
    AccountManager.prototype.saveToDiskDebounced = function (...args) {
      armed.add(this);
      managerId(this);
      return saveToDiskDebounced.apply(this, args);
    };
    // Session affinity remembers an account index per session; record each change to it.
    const affinity = [];
    const {remember, clearAll} = SessionAffinityStore.prototype;
    SessionAffinityStore.prototype.remember = function (sessionKey, accountIndex, ...rest) {
      affinity.push({op: "remember", session: sessionKey, index: accountIndex});
      return remember.call(this, sessionKey, accountIndex, ...rest);
    };
    SessionAffinityStore.prototype.clearAll = function (...args) {
      affinity.push({op: "clear"});
      return clearAll.apply(this, args);
    };
    // Waits until a save after the first `after` saves has finished (when given), then until no
    // save is armed or running. Gives up after 15 s and says so; the caller's checks then fail.
    const settle = async (after) => {
      const deadline = Date.now() + 15_000;
      const busy = () => saving > 0 || [...armed].some((manager) => manager.saveDebounceTimer || manager.pendingSave);
      while ((after !== undefined && !saves.slice(after).some((entry) => entry.persisted)) || busy()) {
        if (Date.now() > deadline) return false;
        await sleep(25);
      }
      return true;
    };

    // The fake upstream: a Responses request whose input names a held request waits for its
    // release; "ok" completes the turn, "break" ends the stream after the first event.
    const upstreamLog = [];
    const holds = new Map();
    const deferred = () => {
      let resolve;
      const promise = new Promise((done) => { resolve = done; });
      return {promise, resolve};
    };
    const event = (payload) => `data: ${JSON.stringify(payload)}\n\n`;
    const upstream = http.createServer(async (req, res) => {
      let body = "";
      for await (const chunk of req) body += chunk;
      const entry = {path: new URL(req.url, "http://upstream").pathname,
        token: (req.headers.authorization ?? "").replace(/^Bearer\s+/i, ""), input: null};
      try { entry.input = JSON.parse(body).input ?? null; } catch { /* not JSON */ }
      upstreamLog.push(entry);
      const rejection = rejections?.[entry.token];
      if (rejection) {
        res.writeHead(rejection.status, {"content-type": "application/json"});
        res.end(JSON.stringify(rejection.body));
      } else if (entry.path.endsWith("/codex/responses")) {
        const hold = holds.get(entry.input);
        let reply = "ok";
        if (hold) {
          hold.received.resolve(entry);
          reply = await hold.released.promise;
        }
        res.writeHead(200, {"content-type": "text/event-stream"});
        const created = event({type: "response.created", response: {id: `resp_${entry.input}`, status: "in_progress"}});
        if (reply === "break") {
          res.write(created, () => res.socket.destroy());
          return;
        }
        res.end(created + event({type: "response.completed", response: {id: `resp_${entry.input}`, status: "completed"}}));
      } else if (entry.path.endsWith("/models")) {
        res.writeHead(200, {"content-type": "application/json"});
        res.end(JSON.stringify({models: [{slug: CURRENT_CODEX_MODEL}]}));  // the catalog native mode checks
      } else {
        res.writeHead(404, {"content-type": "application/json"});
        res.end(JSON.stringify({error: {message: "not served by the oracle"}}));
      }
    });
    await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));
    const base = `http://127.0.0.1:${upstream.address().port}/backend-api`;
    // Every request upstream's code makes goes to the fake upstream or fails: nothing reaches OpenAI.
    proxyFetch.setProxyFetchImpl(async (input, init) => {
      const url = typeof input === "string" ? input : String(input?.url ?? input);
      if (!url.startsWith(`${base}/`)) throw Error(`oracle refused a request to ${url}`);
      return fetch(input, init);
    });
    // `nativeOpenai` is the app router's mode (scripts/codex-app-router.js); the default is scripts/codex.js's.
    const proxy = await startRuntimeRotationProxy({clientApiKey: key, upstreamBaseUrl: base, host: "127.0.0.1", port: 0,
      nativeOpenai: nativeOpenai === true, forcedAccountIndex: forcedAccountIndex ?? undefined});

    const inflight = new Map();
    const send = (id, kind, session) => {
      const headers = {authorization: `Bearer ${key}`, "content-type": "application/json",
        ...(session ? {session_id: session} : {})};
      const sent = kind === "models"
        ? fetch(`${proxy.baseUrl}/v1/models`, {headers})
        : fetch(`${proxy.baseUrl}/v1/responses`, {method: "POST", headers,
          body: JSON.stringify({model: CURRENT_CODEX_MODEL, input: id, stream: true})});
      const result = sent
        .then(async (response) => ({status: response.status, body: await response.text().catch((error) => `broken: ${error.message}`)}))
        .catch((error) => ({status: null, body: `failed: ${error.message}`}));
      inflight.set(id, result);
      return result;
    };
    // Every answer carries how many saves the router had made by then, and the affinity log.
    const emit = (payload) => io.emit({...payload, saveCount: saves.length, affinity});
    try {
      emit({event: "ready"});
      for (let command = await io.next(); command && command.cmd !== "close"; command = await io.next()) {
        if (command.cmd === "request" && command.hold) {
          const hold = {received: deferred(), released: deferred()};
          holds.set(command.id, hold);
          // A request the router answers without reaching the upstream is reported, not awaited forever.
          const reached = await Promise.race([hold.received.promise,
            send(command.id, command.kind, command.session).then((result) => ({unreached: result}))]);
          if (reached.unreached) throw Error(`the held request never reached the upstream: ${JSON.stringify(reached.unreached)}`);
          emit({event: "held", id: command.id, token: reached.token});
        } else if (command.cmd === "request") {
          const before = upstreamLog.length;
          const result = await send(command.id, command.kind, command.session);
          emit({event: "done", id: command.id, ...result, upstream: upstreamLog.slice(before)});
        } else if (command.cmd === "release") {
          holds.get(command.id).released.resolve(command.reply ?? "ok");
          emit({event: "done", id: command.id, ...(await inflight.get(command.id))});
        } else if (command.cmd === "settle") {
          const settled = await settle(command.after);
          emit({event: "settled", settled, saves});
        } else {
          throw Error(`Unknown router command: ${command.cmd}`);
        }
      }
    } finally {
      await proxy.close();
      await new Promise((resolve) => upstream.close(resolve));
    }
    return {saves, upstream: upstreamLog, affinity};
  },
});

// The first stdin line is the request. Session ops (router_session) read later lines as
// commands and answer each with a JSON line of their own; the result is always the last line.
const {createInterface} = await import("node:readline");
const lines = createInterface({input: process.stdin, crlfDelay: Infinity})[Symbol.asyncIterator]();
const first = await lines.next();
const request = JSON.parse(first.done ? "" : first.value);
const op = ops[request.op];
if (!op) throw Error(`Unknown oracle op: ${request.op}`);
const io = {
  next: async () => {
    const line = await lines.next();
    return line.done ? null : JSON.parse(line.value);
  },
  emit: (payload) => process.stdout.write(JSON.stringify(payload) + "\n"),
};
const result = await op(request, io);
await lines.return();
process.stdin.destroy();
process.stdout.write(JSON.stringify(result) + "\n");
