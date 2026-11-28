#!/usr/bin/env node
import React from "react";
import {createRequire} from "node:module";
import {render} from "ink";
import {backend,themes,type Theme} from "./backend.js";
import {Dashboard,quotaText,type LoginRequest,type View} from "./dashboard.js";
import {selectRow,rowLabel,key,type Operation,type Row} from "./model.js";

const {version}=createRequire(import.meta.url)("../package.json") as {version:string};
const HELP=`Codex Swap

Usage
  codex-swap                          Open the terminal dashboard
  codex-swap list [--json]            List accounts and cached usage
  codex-swap status [--json]          Show selection and routing status
  codex-swap switch [slot|email]      Choose an account and pin it
  codex-swap watch                    Watch five-hour and weekly usage
  codex-swap auto [status|on]         Open or change automatic selection
  codex-swap add [slot|email]         Add a login or sign in to a saved entry again
  codex-swap enable <slot|email>      Return an account to the pool
  codex-swap disable <slot|email>     Take an account out of routing
  codex-swap remove <slot|email> --yes
  codex-swap theme [system|dark|light]
  codex-swap run [-- codex arguments] Start or resume an interactive Codex session

Set up the official Codex CLI first. If two accounts share an email, use the
slot shown by list. Managed selection applies to Codex routed through the pool.
`;

async function ui(initialView:View) {
  if(!process.stdin.isTTY || !process.stdout.isTTY)
    throw Error("The dashboard needs an interactive terminal. Use codex-swap list --json for scripts.");
  let notice="";
  let view=initialView;
  for(;;) {
    let login: LoginRequest | undefined;
    const instance=render(<Dashboard api={backend} initialView={view} initialNotice={notice} onLogin={r=>{login=r;}}/>);
    await instance.waitUntilExit();
    if(!login)return;
    try {notice=await backend.add(login.target);}
    catch(error) {notice=error instanceof Error?error.message:"Sign-in did not complete.";}
    view="home";
  }
}
function publicRow(row:Row|null) {
  if(!row)return null;
  const {slot,email,workspace,health,enabled}=row;
  return {slot,email,workspace,health,enabled};
}
async function status(asJson:boolean,includeRows:boolean) {
  const s=await backend.snapshot();
  if(asJson) {
    console.log(JSON.stringify({
      mode:s.mode,selected:publicRow(s.selected),lastRouted:publicRow(s.lastRouted),reason:s.reason,
      accounts:s.accounts.map(a=>({...publicRow(a),quota:s.quotas[key(a.ref)]??null}))
    },null,2));
    return;
  }
  console.log(`Mode: ${s.mode==="pinned"?"Pinned":"Automatic"}`);
  console.log("Selected: "+(s.selected?rowLabel(s.selected):"—"));
  console.log("Last routed: "+(s.lastRouted?rowLabel(s.lastRouted):"—"));
  if(s.reason)console.log(s.reason);
  if(includeRows)for(const a of s.accounts) console.log(`${rowLabel(a)} · ${a.health} · ${quotaText(s.quotas[key(a.ref)])}`);
  if(!s.accounts.length)console.log("No saved accounts. Run codex-swap add.");
}
function usage(text:string): never {
  throw Error("Usage: codex-swap "+text);
}

async function main() {
  const [command, ...args]=process.argv.slice(2);
  if(!command) return ui("home");
  if(["help","--help","-h"].includes(command)) {console.log(HELP);return;}
  if(command==="--version"||command==="-V"){console.log("codex-swap "+version);return;}
  if(command==="run") {
    if(args.length>0&&args[0]!=="--")usage("run [-- codex arguments]");
    process.exitCode=await backend.run(args.slice(1));
    return;
  }
  if(command==="list"||command==="status"){
    if(args.length>1||(args[0]&&args[0]!=="--json"))usage(command+" [--json]");
    return status(args[0]==="--json",command==="list");
  }
  if(command==="watch"){
    if(args.length)usage("watch");
    return ui("watch");
  }
  if(command==="auto"){
    if(!args.length)return ui("auto");
    if(args.length!==1 || !["status","on"].includes(args[0]))usage("auto [status|on]");
    if(args[0]==="status")return status(false,false);
    await backend.change("auto");
    console.log("Automatic selection is on.");
    return;
  }
  if(command==="theme"){
    if(!args.length)return ui("theme");
    const theme=themes.find(x=>x.toLowerCase()===args[0].toLowerCase()) as Theme|undefined;
    if(!theme||args.length!==1)usage("theme [system|dark|light]");
    await backend.setTheme(theme);
    console.log("Theme saved: "+theme);
    return;
  }
  if(command==="add"){
    if(args.length>1||args[0]?.startsWith("-"))usage("add [slot|email]");
    const target=args[0]?selectRow((await backend.snapshot()).accounts,args[0]).ref:undefined;
    console.log(await backend.add(target));
    return;
  }
  if(command==="switch"||command==="enable"||command==="disable"||command==="remove"){
    if(command==="switch"&&!args.length)return ui("switch");
    if(!args[0] || (command==="remove" ? args.length!==2||args[1]!=="--yes" : args.length!==1))
      usage(command+" <slot|email>"+(command==="remove"?" --yes":""));
    const target=selectRow((await backend.snapshot()).accounts,args[0]);
    await backend.change(command as Operation,target.ref);
    const result=command==="switch"?"Pinned":command==="enable"?"Enabled":command==="disable"?"Disabled":"Removed";
    console.log(`${result} ${rowLabel(target)}.`);
    return;
  }
  throw Error("Unknown command. Run codex-swap --help.");
}

try {await main();}
catch(error) {
  const message=error instanceof Error ? error.message : "";
  // Only present intentional user-facing errors. Upstream errors can include raw data.
  const safe=/^(?:Usage: codex-swap |The dashboard needs|The Codex backend could not|Unknown command|There are no saved|Add or enable|No matching saved|That email|That account|The selected account|Account selection state|Managed Codex requires|The managed launcher needs|Sign-in requires|Sign-in did not|Saved accounts could not|Saved account storage|Could not save the account change)/;
  console.error(safe.test(message)?message:"Codex Swap could not complete that operation. Check the local Codex setup.");
  process.exitCode=1;
}
