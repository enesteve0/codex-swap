import assert from "node:assert/strict";
import test from "node:test";
import {mutate,ref,rows,selectRow,clean,placeWindows} from "../dist/model.js";

const account=(recordId, workspace, email="same@example.test")=>({
  recordId,email,accountId:workspace,
  workspaces:[{id:workspace, name:workspace,enabled:true}],
  refreshToken:"fixture-only",addedAt:10,lastUsed:0,
});
const a=account("fixture-a","Personal");
const b=account("fixture-b","Business");
const c=account("fixture-c","Client","other@example.test");
const pool=(accounts=[a,b,c])=>({version:3,accounts,activeIndex:0,activeIndexByFamily:{codex:0},affinityGeneration:7});

test("duplicate email requires a slot, and reordered accounts still target the saved record",()=>{
  assert.throws(()=>selectRow(rows([a,b]),a.email),/multiple workspaces/);
  const selection=selectRow(rows([a,b]),"2");
  const updated=mutate(pool([c,b,a]),"switch",selection.ref);
  assert.equal(updated.pinnedAccountIndex,1);
  assert.equal(updated.accounts[updated.pinnedAccountIndex].recordId,b.recordId);
  assert.equal(updated.affinityGeneration,8);
});
test("a stale workspace or removed record cannot be touched",()=>{
  assert.throws(()=>mutate(pool([a,c]),"remove",ref(b)),/changed/);
  assert.throws(()=>mutate(pool([a,{...b,workspaces:[{id:"Changed",enabled:true}]}]),"disable",ref(b)),/changed/);
});
test("disable a pinned account and return it to the pool",()=>{
  const pinned=mutate(pool(),"switch",ref(b));
  const disabled=mutate(pinned,"disable",ref(b));
  assert.equal(disabled.accounts[1].enabled,false);
  assert.equal(disabled.pinnedAccountIndex,undefined);
  assert.throws(()=>mutate(disabled,"switch",ref(b)),/unavailable/);
  const enabled=mutate(disabled,"enable",ref(b));
  assert.equal(enabled.accounts[1].enabled,true);
  assert.equal(enabled.accounts[0].enabled,undefined);
});
test("remove a different account without assigning its slot to the pin",()=>{
  const pinned=mutate(pool(),"switch",ref(b));
  const after=mutate(pinned,"remove",ref(a));
  assert.equal(after.pinnedAccountIndex,0);
  assert.equal(after.accounts[0].recordId,b.recordId);
  assert.equal(mutate(after,"auto").pinnedAccountIndex,undefined);
  assert.equal(mutate(after,"remove",ref(b)).pinnedAccountIndex,undefined);
});
test("a manual pin clears only the target's rate-limit markers",()=>{
  const limited=pool([a,{...b,rateLimitResetTimes:{codex:Date.now()+60_000}},{...c,rateLimitResetTimes:{codex:1}}]);
  const pinned=mutate(limited,"switch",ref(b));
  assert.equal(pinned.accounts[1].rateLimitResetTimes,undefined);
  assert.deepEqual(pinned.accounts[2].rateLimitResetTimes,{codex:1});
  assert.ok(limited.accounts[1].rateLimitResetTimes,"the input pool is not modified");
});
test("usage windows are labelled by their length, not their position",()=>{
  const five={usedPercent:20,resetAtMs:1,minutes:300}, week={usedPercent:70,resetAtMs:2,minutes:10080};
  assert.deepEqual(placeWindows([five,week]),{fiveHour:{usedPercent:20,resetAtMs:1},weekly:{usedPercent:70,resetAtMs:2}});
  assert.deepEqual(placeWindows([week,five]),{fiveHour:{usedPercent:20,resetAtMs:1},weekly:{usedPercent:70,resetAtMs:2}});
  assert.deepEqual(placeWindows([week,undefined]),{weekly:{usedPercent:70,resetAtMs:2}});
  assert.deepEqual(placeWindows([{usedPercent:5},{usedPercent:6}]),{fiveHour:{usedPercent:5,resetAtMs:undefined},weekly:{usedPercent:6,resetAtMs:undefined}});
  assert.deepEqual(placeWindows([{usedPercent:5,minutes:1440},{}]),{});
});
test("terminal controls are stripped from untrusted account labels",()=>{
  assert.equal(clean("\x1b\u202ehello\n"),"  hello ");
});
