import assert from "node:assert/strict";
import test from "node:test";
import {mkdtemp, rm, writeFile, mkdir, readFile} from "node:fs/promises";
import {existsSync} from "node:fs";
import {tmpdir} from "node:os";
import {dirname,join} from "node:path";
import {pathToFileURL} from "node:url";
import {createRequire} from "node:module";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {adaptLauncher,adaptLoginFlow} from "../dist/launcher-hook.js";
import {backendEnv} from "../dist/backend.js";
import {mutate,ref} from "../dist/model.js";
const require=createRequire(import.meta.url);
const root=dirname(require.resolve("codex-multi-auth/package.json"));

test("portable loader adapts the exact shipped upstream launcher and rejects unexpected versions",async()=>{
  const source=await readFile(join(root,"scripts/codex.js"),"utf8");
  const patched=adaptLauncher(source);
  assert.match(patched,/DatabaseSync/);
  assert.match(patched,/readOnly: true/);
  assert.match(patched,/nativeOpenai: true/);
  assert.match(patched,/model_provider="openai"/);
  assert.match(patched,/if \(process\.env\.CODEX_SWAP_LAUNCH === "1"\) return false;/);
  // Every real Codex spawn drops the install-setup opt-out meant for manager children.
  assert.match(patched,/const \{ npm_config_ignore_scripts: _installOptOut, \.\.\.childEnv \} = captureOutput/);
  assert.match(patched,/pickResumeThread\(\{ \.\.\.pickerRequest, codexBin: realCodexBin, env: pickerEnv \}\)/);
  assert.throws(()=>adaptLauncher("unsupported source"),/Unsupported/);
  assert.equal(await readFile(join(root,"scripts/codex.js"),"utf8"),source);
});

test("a cancelled sign-in method prompt exits instead of re-entering it",async()=>{
  const source=await readFile(join(root,"dist/lib/codex-manager/login-flow.js"),"utf8");
  assert.match(adaptLoginFlow(source),
    /if \(signInMode === "cancel"\) \{\n\s+if \(!explicitSignInMode && existingCount > 0\) \{/);
  assert.throws(()=>adaptLoginFlow("unsupported source"),/Unsupported/);
});

test("the loader is safe in other Node processes that managed Codex starts",async()=>{
  // A static registerHooks import fails to link before Node 22.15, in any project process.
  const hook=await readFile(new URL("../dist/launcher-hook.js",import.meta.url),"utf8");
  assert.doesNotMatch(hook,/import\s*\{[^}]*registerHooks[^}]*\}\s*from\s*["']node:module["']/);
  const {stdout}=await promisify(execFile)(process.execPath,
    ["--import="+new URL("../dist/launcher-hook.js",import.meta.url).href,"-e","console.log('ok')"],
    {cwd:tmpdir(),env:{...process.env,CODEX_SWAP_LAUNCH:"1"}});
  assert.equal(stdout.trim(),"ok");
});

test("backend children skip the one-time install setup without claiming its marker",async()=>{
  const dir=await mkdtemp(join(tmpdir(),"codex-swap-first-run-"));
  const {ensureFirstRunSetup}=await import(pathToFileURL(join(root,"dist/lib/runtime/first-run.js")).href);
  const calls=[];
  const step=name=>async()=>{calls.push(name);return "completed";};
  const deps={installedContext:true,markerPath:join(dir,"first-run.json"),notify:()=>{},
    resolveRotation:()=>true,detectDesktopApp:()=>true,
    enforceAuthStore:step("config.toml"),bindCodexApp:step("desktop app"),installLauncher:step("launcher")};
  // A minimal base keeps CI variables out, so the opt-out under test is the only gate.
  const base={PATH:process.env.PATH};
  try {
    // The managed launcher starts manager children too; the launcher adapter strips the
    // opt-out before Codex starts (asserted in the adapter test above).
    for(const kind of ["status","login","run"])
      assert.deepEqual(await ensureFirstRunSetup({...deps,env:backendEnv(kind,base)}),{ran:false,reason:"ci"});
    assert.deepEqual(calls,[]);
    assert.equal(existsSync(deps.markerPath),false);
    // Control: the same setup runs without the opt-out.
    assert.equal((await ensureFirstRunSetup({...deps,env:base})).ran,true);
    assert.deepEqual(calls,["config.toml","desktop app","launcher"]);
  } finally {await rm(dir,{recursive:true,force:true});}
});

test("live runtime honors a per-thread manual change and falls back on a quota rejection",async()=>{
  const home=await mkdtemp(join(tmpdir(),"codex-swap-router-"));
  const folder=join(home,"multi-auth");
  await mkdir(folder);
  process.env.CODEX_HOME=home;
  process.env.CODEX_MULTI_AUTH_DIR=folder;
  process.env.CODEX_MULTI_AUTH_SYNC_CODEX_CLI="0";
  process.env.CODEX_AUTH_PREEMPTIVE_QUOTA_ENABLED="0";
  process.env.CODEX_MULTI_AUTH_MODEL_CAPACITY_RETRY_MS="0";
  const mod=file=>import(pathToFileURL(join(root,"dist/lib",file)).href);
  const {AccountManager}=await mod("accounts.js");
  const {startRuntimeRotationProxy}=await mod("runtime-rotation-proxy.js");
  const {withAccountStorageTransaction}=await mod("storage.js");
  const path=join(folder,"openai-codex-accounts.json");
  const quota=()=>Response.json({error:{type:"usage_limit_reached",message:"Fixture is at quota"}},{status:429,headers:{"retry-after":"60"}});
  const accounts=["fixture-a","fixture-b"].map(id=>({
    accountId:id,recordId:id,email:id+"@example.test", refreshToken:"refresh-"+id,accessToken:"access-"+id,
    expiresAt:Date.now()+3600_000,lastUsed:0,addedAt:100,enabled:true,
  }));
  const pool={version:3,accounts,activeIndex:0};
  await writeFile(path,JSON.stringify(pool));
  let blockA=false;
  const attempts=[];
  const proxy=await startRuntimeRotationProxy({
    nativeOpenai:true, clientApiKey:"local-fixture-key",accountManager:new AccountManager(undefined,pool),
    readNativeAccountStorage:async()=>JSON.parse(await readFile(path,"utf8")),readApiRoutes:async()=>[],
    fetchImpl:async(url,options)=>{
      if(!new URL(url).pathname.endsWith("/responses"))
        return Response.json({models:[{slug:"gpt-6.2-sol",display_name:"Fixture Sol",supported_reasoning_levels:[{effort:"medium",description:"Medium"}]}]});
      const account=new Headers(options.headers).get("authorization");
      attempts.push(account);
      return blockA&&account==="Bearer access-fixture-a"?quota():Response.json({id:"fixture",status:"completed",output:[]});
    },
  });
  async function turn(input) {
    const r=await fetch(proxy.baseUrl+"/responses",{
      method:"POST",headers:{authorization:"Bearer local-fixture-key","content-type":"application/json"},
      body:JSON.stringify({model:"gpt-6.2-sol",input,stream:false,session_id:"same-thread"}),
      signal:AbortSignal.timeout(6000)
    });
    await r.text(); return r.status;
  }
  async function change(action,account) {
    await withAccountStorageTransaction(async(current,persist)=>persist(mutate(current,action,account&&ref(account))));
  }
  try {
    assert.equal(await turn("first"),200);
    await change("switch",accounts[1]);
    await new Promise(resolve=>setTimeout(resolve,350));
    assert.equal(await turn("same thread, switched"),200);
    assert.deepEqual(attempts.slice(0,2),["Bearer access-fixture-a","Bearer access-fixture-b"]);
    await change("switch",accounts[0]);
    await change("auto");
    await new Promise(resolve=>setTimeout(resolve,350));
    blockA=true;
    assert.equal(await turn("same thread, quota failure"),200);
    assert.deepEqual(attempts.slice(2),["Bearer access-fixture-a","Bearer access-fixture-b"]);
  } finally {
    await proxy.close();
    await rm(home,{recursive:true,force:true,maxRetries:3});
  }
});
