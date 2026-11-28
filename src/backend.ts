import {readFile, mkdir, writeFile, rename, rm} from "node:fs/promises";
import {createRequire} from "node:module";
import {dirname, join, resolve} from "node:path";
import {homedir} from "node:os";
import {pathToFileURL} from "node:url";
import {randomUUID} from "node:crypto";
import {spawn, execFile} from "node:child_process";
import {promisify} from "node:util";
import {getStoragePath, normalizeAccountStorage, withAccountStorageTransaction, setStoragePath,
  type AccountStorageV3} from "codex-multi-auth/storage";
import {rows, key, ref, mutate, clean, placeWindows, type AccountRef, type Operation, type Snapshot, type Quota,
  type WindowReading} from "./model.js";

const exec = promisify(execFile);
const require = createRequire(import.meta.url);
const root = dirname(require.resolve("codex-multi-auth/package.json"));
const manager = join(root,"scripts","codex-multi-auth.js");
const launcher = join(root,"scripts","codex.js");
const hookUrl = new URL("./launcher-hook.js",import.meta.url);
const prefPath = join(process.env.XDG_CONFIG_HOME || (process.platform==="win32" && process.env.APPDATA) ||
  join(homedir(),".config"),"codex-swap","preferences.json");

export const themes = ["System","Dark","Light"] as const;
export type Theme = typeof themes[number];
export type Backend = {
  snapshot(): Promise<Snapshot>;
  quotas(signal: AbortSignal): Promise<Record<string,Quota>>;
  change(action: Operation, target?: AccountRef): Promise<void>;
  add(target?: AccountRef): Promise<string>;
  run(args: string[]): Promise<number>;
  theme(): Promise<Theme>;
  setTheme(theme: Theme): Promise<void>;
};

/** Environment for a backend child: the manager's `status`, its `login`, or the managed launcher (`run`). */
export function backendEnv(kind: "status" | "login" | "run", base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const child = {...base};
  for (const k of Object.keys(child)) {
    if (/^(?:OPENAI_API_KEY|OPENAI_BASE_URL|CODEX_SWAP_LAUNCH|CODEX_API_KEY|CODEX_ACCESS_TOKEN|NODE_OPTIONS|CODEX_MULTI_AUTH_BYPASS|CODEX_MULTI_AUTH_FORCE_ACCOUNT(?:_INDEX)?|CODEX_MULTI_AUTH_RUNTIME_PROXY_UPSTREAM_BASE_URL)$/i.test(k)) delete child[k];
  }
  // Status prints JSON on stdout, where upstream console logging would corrupt it.
  if (kind === "status") delete child.CODEX_CONSOLE_LOG;
  Object.assign(child,{
    CODEX_MULTI_AUTH_SYNC_CODEX_CLI:"0",
    CODEX_MULTI_AUTH_AUTO_SYNC_ON_STARTUP:"0",
    CODEX_MULTI_AUTH_FORCE_FILE_AUTH_STORE:"0",
  });
  // The manager's one-time install setup can rewrite config.toml, bind the desktop app,
  // and install launchers. Its own --ignore-scripts opt-out skips that without claiming
  // the setup marker. The managed launcher also starts manager children, so it gets the
  // opt-out too; the adapter removes it before Codex starts, or npm there would skip scripts.
  child.npm_config_ignore_scripts = "true";
  if (kind !== "status") Object.assign(child,{CODEX_SWAP_LAUNCH:"1", NODE_OPTIONS:`--import=${hookUrl.href}`});
  if (kind === "run") Object.assign(child,{
    CODEX_MULTI_AUTH_RUNTIME_ROTATION_PROXY:"1",
    // An inherited global HTTP proxy must not capture the loopback router connection.
    NO_PROXY:[child.NO_PROXY,"localhost","127.0.0.1","::1"].filter(Boolean).join(","),
    no_proxy:[child.no_proxy,"localhost","127.0.0.1","::1"].filter(Boolean).join(","),
  });
  return child;
}

async function primary(): Promise<AccountStorageV3 | null> {
  setStoragePath(null);
  let raw: string;
  try {raw = await readFile(getStoragePath(),"utf8");}
  catch (err) {
    if ((err as NodeJS.ErrnoException).code==="ENOENT") return null;
    throw Error("Saved accounts could not be read.");
  }
  try {
    const pool=normalizeAccountStorage(JSON.parse(raw));
    if (pool) return pool;
  } catch { /* Avoid printing a malformed file's value. */ }
  throw Error("Saved account storage could not be validated.");
}

function spawned(file:string,args:string[], options:NodeJS.ProcessEnv): Promise<number> {
  // The child owns terminal input until it exits. A stream left reading by an earlier
  // Ink render would otherwise take a share of the keystrokes typed into the child.
  process.stdin.pause();
  return new Promise((done,reject) => {
    const child=spawn(process.execPath,[file,...args],{stdio:"inherit",env:options,shell:false});
    child.once("error",()=>reject(Error("The Codex backend could not start.")));
    child.once("exit",(code, signal)=>done(code ?? (signal==="SIGINT"?130:1)));
  });
}

type CachedWindow = {usedPercent?: number; resetAtMs?: number; windowMinutes?: number};
type CachedStatus = {
  runtimeInUseIndex?: number | null;
  recommendationReason?: string;
  accounts?: Array<{index:number; quota?: unknown; reason?: string; lastInferenceRequestAt?: number}>;
};

async function getSnapshot(): Promise<Snapshot> {
  const p=await primary();
  const items=rows(p?.accounts ?? []);
  const selected=items[p?.pinnedAccountIndex ?? p?.activeIndexByFamily?.codex ?? p?.activeIndex ?? -1] ?? null;
  const snapshot:Snapshot={accounts:items,selected,lastRouted:null,
    mode:p?.pinnedAccountIndex!==undefined?"pinned":"automatic",reason:"",quotas:{}};
  if(!items.length) return snapshot;
  try {
    // The embedded model inventory can reach several megabytes.
    const response=await exec(process.execPath,[manager,"status","--json"],{env:backendEnv("status"),timeout:5000,maxBuffer:8_000_000});
    const status:CachedStatus=JSON.parse(response.stdout);
    const latest=rows((await primary())?.accounts??[]);
    if (latest.length!==items.length || latest.some((row,i)=>key(row.ref)!==key(items[i].ref))) return snapshot;
    const routedIndex=status.runtimeInUseIndex;
    const prior=(status.accounts??[]).filter(a=>typeof a.lastInferenceRequestAt==="number"&&a.lastInferenceRequestAt>0)
      .sort((a,b)=>b.lastInferenceRequestAt!-a.lastInferenceRequestAt!)[0]?.index;
    const last=typeof routedIndex==="number"?routedIndex:prior;
    snapshot.lastRouted=typeof last==="number"?items[last]??null:null;
    if (typeof status.recommendationReason==="string") snapshot.reason=clean(status.recommendationReason);
    for (const a of status.accounts??[]) {
      const row=items[a.index];
      if (!row || !a.quota) continue;
      const q=a.quota as {updatedAt?: number; primary?: CachedWindow; secondary?: CachedWindow};
      const observe=Number(q.updatedAt);
      const reading=(w?: CachedWindow): WindowReading|undefined=>w&&{usedPercent:w.usedPercent,resetAtMs:w.resetAtMs,minutes:w.windowMinutes};
      if (Number.isFinite(observe)) snapshot.quotas[key(row.ref)]={observedAt:observe,...placeWindows([reading(q.primary),reading(q.secondary)])};
    }
  } catch {snapshot.reason="Runtime status is unavailable. Saved accounts are still shown.";}
  return snapshot;
}

function validWindow(v: unknown): WindowReading | undefined {
  if (!v || typeof v!=="object") return undefined;
  const w=v as {used_percent?:unknown;reset_at?:unknown;limit_window_seconds?:unknown};
  if (typeof w.used_percent!=="number" || !Number.isFinite(w.used_percent) ||
      w.used_percent<0 || w.used_percent>100) return undefined;
  const reset=typeof w.reset_at==="number"&&Number.isFinite(w.reset_at)?w.reset_at*1000:undefined;
  const seconds=w.limit_window_seconds;
  return {usedPercent:w.used_percent,resetAtMs:reset,
    minutes:typeof seconds==="number"&&Number.isFinite(seconds)&&seconds>0?seconds/60:undefined};
}

async function fetchQuotas(signal: AbortSignal): Promise<Record<string,Quota>> {
  const accounts=(await primary())?.accounts??[];
  const {automaticCheckWorkspaceId} = await import(pathToFileURL(join(root,"dist/lib/runtime/automatic-account-checks.js")).href) as {
    automaticCheckWorkspaceId(a: AccountStorageV3["accounts"][number]): string | undefined
  };
  const {fetchWithProxy} = await import(pathToFileURL(join(root,"dist/lib/request/proxy-fetch.js")).href) as {fetchWithProxy: typeof fetch};
  const out:Record<string,Quota>={};
  for(let i=0;i<accounts.length&&!signal.aborted;i+=3) {
    await Promise.all(accounts.slice(i,i+3).map(async a=>{
      const k=key(ref(a)), workspace=automaticCheckWorkspaceId(a);
      if(a.enabled===false || a.authInvalidatedAt || !workspace || !a.accessToken || (a.expiresAt??0)<Date.now()+1000) {
        out[k]={observedAt:Date.now(),unavailable:true}; return;
      }
      try {
        const claim=JSON.parse(Buffer.from(a.accessToken.split(".")[1],"base64url").toString())
          ["https://api.openai.com/auth"];
        const user=claim?.chatgpt_user_id ?? claim?.user_id;
        if(!user) throw Error("Identity unavailable");
        const response=await fetchWithProxy("https://chatgpt.com/backend-api/wham/usage",{
          method:"GET",redirect:"error",
          headers:{authorization:"Bearer "+a.accessToken,"chatgpt-account-id":workspace,"cache-control":"no-cache",accept:"application/json"},
          signal:AbortSignal.any([signal,AbortSignal.timeout(5000)]),
        });
        if(!response.ok) {
          await response.body?.cancel();
          throw Error("Usage unavailable");
        }
        const q=await response.json() as {account_id:string; user_id:string; rate_limit?:{primary_window?:unknown;secondary_window?:unknown}};
        if(q.account_id!==workspace || q.user_id!==user) throw Error("Workspace could not be verified");
        out[k]={observedAt:Date.now(),
          ...placeWindows([validWindow(q.rate_limit?.primary_window),validWindow(q.rate_limit?.secondary_window)])};
      } catch {out[k]={observedAt:Date.now(),unavailable:true};}
    }));
  }
  return out;
}

export const backend:Backend={
  snapshot:getSnapshot,
  quotas:fetchQuotas,
  async change(action,target) {
    await primary(); // Refuse a malformed primary before attempting the transaction.
    await withAccountStorageTransaction(async (current,persist)=> {
      const revised=mutate(current,action,target);
      try { await persist(revised); }
      catch { throw Error("Could not save the account change. Try again after other Codex account operations finish."); }
    });
  },
  async add(target) {
    if(!process.stdin.isTTY) throw Error("Sign-in requires an interactive terminal.");
    const before=(await primary())?.accounts??[];
    const args=["login","--preserve-selection"];
    let refreshIndex: number | undefined;
    if(target) {
      const matches=rows(before).filter(r=>key(r.ref)===key(target));
      if(matches.length!==1) throw Error("The selected account or workspace changed.");
      refreshIndex=matches[0].slot;
      args.push("--account",String(refreshIndex));
    }
    if(await spawned(manager,args,backendEnv("login"))!==0) throw Error("Sign-in did not complete.");
    const after=(await primary())?.accounts??[];
    // The manager may exit zero when browser sign-in was cancelled.
    if(target) {
      const previous=before[(refreshIndex??1)-1];
      // Match the record alone: a refresh can move the entry's selected workspace.
      const updated=after.find(a=>ref(a).id===target.id);
      if(updated && (updated.accessToken!==previous?.accessToken || updated.lastUsed!==previous.lastUsed))
        return "Saved login refreshed.";
      return "No login change detected.";
    }
    if(after.length>before.length) return "Account added.";
    if(after.some((a,i)=>a.accessToken!==before[i]?.accessToken)) return "Existing saved login updated.";
    return "No account change detected.";
  },
  async run(args) {
    if(!process.stdin.isTTY||!process.stdout.isTTY) throw Error("Managed Codex requires an interactive terminal.");
    const pool=await primary();
    if(!pool?.accounts.some(a=>a.enabled!==false)) throw Error("Add or enable a Codex account first.");
    const home=resolve(process.env.CODEX_HOME || join(homedir(),".codex"));
    try {
      const auth=JSON.parse(await readFile(join(home,"auth.json"),"utf8"));
      if (auth.auth_mode!=="chatgpt" || !auth.tokens?.access_token) throw Error("Login missing");
    } catch { throw Error("The managed launcher needs a file-backed ChatGPT login. Run codex login using file credential storage."); }
    // NODE_OPTIONS carries the loader to the router's own child process as well.
    // The file store override matches the auth.json checked above without editing config.toml.
    return spawned(launcher,["--no-daemon","-c",'cli_auth_credentials_store="file"',...args],backendEnv("run"));
  },
  async theme(){
    try {
      const p=JSON.parse(await readFile(prefPath,"utf8"));
      return themes.includes(p.theme)?p.theme:"System";
    } catch {return "System";}
  },
  async setTheme(theme){
    const temp=resolve(dirname(prefPath),`.preferences-${randomUUID()}.tmp`);
    await mkdir(dirname(prefPath),{recursive:true,mode:0o700});
    try {
      await writeFile(temp,JSON.stringify({theme})+"\n",{mode:0o600,flag:"wx"});
      await rename(temp,prefPath);
    } finally { await rm(temp,{force:true}); }
  }
};
