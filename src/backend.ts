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
import {rows, key, ref, mutate, clean, type AccountRef, type Operation, type Snapshot, type Quota} from "./model.js";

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

function env(managed = false): NodeJS.ProcessEnv {
  const child = {...process.env};
  for (const k of Object.keys(child)) {
    if (/^(?:OPENAI_API_KEY|OPENAI_BASE_URL|CODEX_SWAP_LAUNCH|CODEX_API_KEY|CODEX_ACCESS_TOKEN|NODE_OPTIONS|CODEX_MULTI_AUTH_BYPASS|CODEX_MULTI_AUTH_FORCE_ACCOUNT(?:_INDEX)?|CODEX_MULTI_AUTH_RUNTIME_PROXY_UPSTREAM_BASE_URL)$/i.test(k)) delete child[k];
  }
  Object.assign(child,{
    CODEX_MULTI_AUTH_SYNC_CODEX_CLI:"0",
    CODEX_MULTI_AUTH_AUTO_SYNC_ON_STARTUP:"0",
    CODEX_MULTI_AUTH_FORCE_FILE_AUTH_STORE:"0",
  });
  if (managed) Object.assign(child,{
    CODEX_SWAP_LAUNCH:"1", NODE_OPTIONS:`--import=${hookUrl.href}`,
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
  return new Promise((done,reject) => {
    const child=spawn(process.execPath,[file,...args],{stdio:"inherit",env:options,shell:false});
    child.once("error",()=>reject(Error("The Codex backend could not start.")));
    child.once("exit",(code, signal)=>done(code ?? (signal==="SIGINT"?130:1)));
  });
}

type CachedStatus = {
  runtimeInUseIndex?: number | null;
  recommendationReason?: string;
  accounts?: Array<{index:number; quota?: Quota; reason?: string; lastInferenceRequestAt?: number}>;
};

async function getSnapshot(): Promise<Snapshot> {
  const p=await primary();
  const items=rows(p?.accounts ?? []);
  const selected=items[p?.pinnedAccountIndex ?? p?.activeIndex ?? -1] ?? null;
  const snapshot:Snapshot={accounts:items,selected,lastRouted:null,
    mode:p?.pinnedAccountIndex!==undefined?"pinned":"automatic",reason:"",quotas:{}};
  if(!items.length) return snapshot;
  try {
    const response=await exec(process.execPath,[manager,"status","--json"],{env:env(),timeout:5000,maxBuffer:1_500_000});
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
      const q=a.quota as Quota & {updatedAt?: number;primary?: Quota["fiveHour"];secondary?: Quota["weekly"]};
      const observe=Number(q.updatedAt);
      if (Number.isFinite(observe)) snapshot.quotas[key(row.ref)]={observedAt:observe,fiveHour:q.primary,weekly:q.secondary};
    }
  } catch {snapshot.reason="Runtime status is unavailable. Saved accounts are still shown.";}
  return snapshot;
}

function validWindow(v: unknown) {
  if (!v || typeof v!=="object") return undefined;
  const w=v as {used_percent?:unknown;reset_at?:unknown};
  if (typeof w.used_percent!=="number" || !Number.isFinite(w.used_percent) ||
      w.used_percent<0 || w.used_percent>100) return undefined;
  const reset=typeof w.reset_at==="number"&&Number.isFinite(w.reset_at)?w.reset_at*1000:undefined;
  return {usedPercent:w.used_percent,resetAtMs:reset};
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
        const fiveHour=validWindow(q.rate_limit?.primary_window), weekly=validWindow(q.rate_limit?.secondary_window);
        out[k]={observedAt:Date.now(),fiveHour,weekly};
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
    if(await spawned(manager,args,env())!==0) throw Error("Sign-in did not complete.");
    const after=(await primary())?.accounts??[];
    // The manager may exit zero when browser sign-in was cancelled.
    if(target) {
      const previous=before[(refreshIndex??1)-1];
      const updated=after.find(a=>key(ref(a))===key(target));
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
    const options=env(true);
    // NODE_OPTIONS carries the loader to the router's own child process as well.
    return spawned(launcher,["--no-daemon",...args],options);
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
