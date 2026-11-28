import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import {render} from "ink-testing-library";
import {Dashboard} from "../dist/dashboard.js";

const delay=(ms=55)=>new Promise(resolve=>setTimeout(resolve,ms));
const rows=["Personal","Business"].map((workspace,i)=>({
  slot:i+1, ref:{id:"record-"+i,workspace},email:"same@example.test",workspace,health:"Ready",enabled:true,
}));
const state={accounts:rows,selected:rows[0],lastRouted:null,mode:"pinned",reason:"",quotas:{}};
function fixture(view="home"){
  const actions=[], logins=[];
  const api={
    snapshot:async()=>state,quotas:async()=>({}),change:async (...args)=>{actions.push(args);},
    theme:async()=>"System",setTheme:async(v)=>{actions.push(["theme",v]);},
    add:async()=>"",run:async()=>0,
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
