import assert from "node:assert/strict";
import test from "node:test";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {mkdtemp,mkdir,writeFile,readFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {readFileSync} from "node:fs";
import {fileURLToPath} from "node:url";
const cli=fileURLToPath(new URL("../dist/cli.js",import.meta.url));
const exec=promisify(execFile);
const {version}=JSON.parse(readFileSync(new URL("../package.json",import.meta.url),"utf8"));

test("CLI lifecycle uses the real storage adapter with an isolated pool",async()=>{
  const home=await mkdtemp(join(tmpdir(),"codex-swap-test-"));
  const folder=join(home,"multi-auth");
  await mkdir(folder);
  const fixture=join(folder,"openai-codex-accounts.json");
  const accounts=["Personal","Business"].map((ws,i)=>({
    accountId:"fixture-workspace-"+i,recordId:"fixture-"+i,email:"test@example.test",
    accessToken:"fixture-sensitive-access-"+i,refreshToken:"fixture-sensitive-refresh-"+i,
    expiresAt:Date.now()+3600_000,addedAt:1+i,lastUsed:0,enabled:true,
    workspaces:[{id:"fixture-workspace-"+i,name:ws,enabled:true}]
  }));
  await writeFile(fixture,JSON.stringify({version:3,accounts,activeIndex:0,activeIndexByFamily:{codex:1}}));
  const child=(...args)=>exec(process.execPath,[cli,...args],{
    env:{...process.env,CODEX_HOME:home,CODEX_MULTI_AUTH_DIR:folder,XDG_CONFIG_HOME:home},
    timeout:10000,
  });
  try {
    assert.match((await child("--help")).stdout,/codex-swap run/);
    assert.equal((await child("--version")).stdout.trim(),"codex-swap "+version);
    const initial=await child("list","--json");
    assert.equal(JSON.parse(initial.stdout).accounts.length,2);
    // Automatic mode shows the router's current Codex cursor.
    assert.equal(JSON.parse(initial.stdout).selected.slot,2);
    assert.doesNotMatch(initial.stdout,/fixture-sensitive|refreshToken|accessToken/);
    await assert.rejects(child("switch","test@example.test"),e=>/multiple workspaces/.test(e.stderr));
    await child("switch","2");
    assert.equal(JSON.parse(await readFile(fixture)).pinnedAccountIndex,1);
    await child("disable","2");
    const changed=JSON.parse(await readFile(fixture));
    assert.equal(changed.pinnedAccountIndex,undefined);
    assert.equal(changed.accounts[0].enabled,true);
    assert.equal(changed.accounts[1].enabled,false);
    await child("enable","2");
    await assert.rejects(child("remove","2"),e=>/--yes/.test(e.stderr));
    await child("remove","2","--yes");
    assert.equal(JSON.parse(await readFile(fixture)).accounts.length,1);
    await child("theme","light");
    assert.equal(JSON.parse(await readFile(join(home,"codex-swap/preferences.json"))).theme,"Light");
  } finally {await rm(home,{recursive:true,force:true,maxRetries:3});}
});
