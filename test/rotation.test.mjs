import assert from "node:assert/strict";
import test from "node:test";
import {mkdtemp, rm, writeFile, mkdir, readFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {dirname,join} from "node:path";
import {pathToFileURL} from "node:url";
import {createRequire} from "node:module";
import {adaptLauncher} from "../dist/launcher-hook.js";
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
  assert.throws(()=>adaptLauncher("unsupported source"),/Unsupported/);
  assert.equal(await readFile(join(root,"scripts/codex.js"),"utf8"),source);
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
