import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import {render} from "ink-testing-library";
import {Dashboard} from "../dist/dashboard.js";
import {key} from "../dist/model.js";

const delay=(ms=55)=>new Promise(resolve=>setTimeout(resolve,ms));
const rows=["Personal","Business"].map((workspace,i)=>({
  slot:i+1, ref:{id:"record-"+i,workspace},email:"same@example.test",workspace,health:"Ready",enabled:true,
}));
const state={accounts:rows,selected:rows[0],lastRouted:null,mode:"pinned",reason:"",quotas:{}};
function fixture(view="home",overrides={}){
  const actions=[], logins=[];
  const api={
    snapshot:async()=>state,quotas:async()=>({}),change:async (...args)=>{actions.push(args);},
    theme:async()=>"System",setTheme:async(v)=>{actions.push(["theme",v]);},
    add:async()=>"",run:async()=>0,...overrides,
  };
  const app=render(React.createElement(Dashboard,{api,initialView:view,onLogin:r=>logins.push(r)}));
  return {...app,actions,logins};
}
const down="\u001b[B", enter="\r", escape="\u001b";

test("main menu exposes all eight actions",async()=>{
  const f=fixture();
  try {
    await delay();
    for(const title of ["Switch account","Watch accounts","Auto-switch view","Add account","Disable / enable account","Remove account","Theme","Quit"])
      assert.match(f.lastFrame(),new RegExp(title.replaceAll("/","\\/")));
  } finally {f.unmount();}
});
test("remove identifies the workspace and Escape writes nothing",async()=>{
  const f=fixture("remove");
  try {
    await delay(); f.stdin.write(down);await delay();
    f.stdin.write(enter);await delay();
    assert.match(f.lastFrame(),/Remove #2 .*Business/);
    f.stdin.write(escape);await delay();
    assert.deepEqual(f.actions,[]);
  } finally {f.unmount();}
});
test("remove, switch and disable target exact selected entries",async()=>{
  for(const [view,action] of [["remove","remove"],["switch","switch"],["toggle","disable"]]){
    const f=fixture(view);
    try {
      await delay();f.stdin.write(down);await delay();f.stdin.write(enter);await delay();
      if(view==="remove"){f.stdin.write(down);await delay();f.stdin.write(enter);await delay();}
      assert.deepEqual(f.actions,[[action,rows[1].ref]]);
    } finally {f.unmount();}
  }
});
test("theme preview cancels without saving; automatic mode clears a pin",async()=>{
  const theme=fixture("theme");
  try {
    await delay();theme.stdin.write(down);await delay();theme.stdin.write(escape);await delay();
    assert.deepEqual(theme.actions,[]);
  } finally {theme.unmount();}
  const auto=fixture("auto");
  try {
    await delay();auto.stdin.write(enter);await delay();
    assert.equal(auto.actions[0][0],"auto");
  } finally {auto.unmount();}
});
test("watch labels missing quota and sign-in selection targets the intended identity",async()=>{
  const watch=fixture("watch");
  try {await delay();assert.match(watch.lastFrame(),/Quota unavailable/);}
  finally {watch.unmount();}
  const add=fixture("add");
  try {await delay();add.stdin.write(enter);await delay();assert.deepEqual(add.logins,[{target:undefined}]);}
  finally {add.unmount();}
});

test("Escape from Add account leaves the browser sign-in untouched",async()=>{
  const f=fixture("add");
  try {
    await delay(); f.stdin.write(escape);await delay();
    assert.deepEqual(f.logins,[]);
    assert.match(f.lastFrame(),/Switch account/);
  } finally {f.unmount();}
});

test("an empty pool points to Add account",async()=>{
  const empty={...state,accounts:[],selected:null,mode:"automatic"};
  const f=fixture("home",{snapshot:async()=>empty});
  try {
    await delay();
    assert.match(f.lastFrame(),/No saved accounts\. Choose Add account\./);
    assert.match(f.lastFrame(),/> Add account/);
    f.stdin.write(enter);await delay();
    assert.match(f.lastFrame(),/> Add new account/);
  } finally {f.unmount();}
});
test("watch marks stale readings and missing windows separately",async()=>{
  const now=Date.now();
  const cached={...state,quotas:{[key(rows[0].ref)]:{observedAt:now-600_000,fiveHour:{usedPercent:12.6,resetAtMs:now+2*3600_000+60_000}}}};
  const f=fixture("watch",{snapshot:async()=>cached});
  try {
    await delay();
    const frame=f.lastFrame();
    assert.match(frame,/5h 13% used · resets in 2h \d+m .*\(stale\)/);
    assert.match(frame,/7d Not reported \(stale\)/);
    assert.match(frame,/Business · Ready\n\s+Quota unavailable/);
  } finally {f.unmount();}
});
test("a stale selection reloads the list so the user can choose again",async()=>{
  const moved=[{...rows[0],ref:{id:"record-0",workspace:"Client"},workspace:"Client"},rows[1]];
  let current=state;
  const f=fixture("switch",{snapshot:async()=>current,change:async()=>{
    current={...state,accounts:moved};
    throw Error("The selected account or workspace has changed. Reopen the account list.");
  }});
  try {
    await delay();f.stdin.write(enter);await delay(120);
    assert.match(f.lastFrame(),/has changed/);
    assert.match(f.lastFrame(),/#1 same@example\.test · Client/);
  } finally {f.unmount();}
});
