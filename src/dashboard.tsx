import React,{useEffect,useRef,useState} from "react";
import {Box,Text,useApp,useInput,useStdout} from "ink";
import {themes,type Backend,type Theme} from "./backend.js";
import {key,rowLabel,type Row,type Snapshot,type Operation,type Window,type Quota} from "./model.js";

export type View = "home"|"switch"|"watch"|"auto"|"add"|"toggle"|"remove"|"confirm"|"theme";
export type LoginRequest = {target?:Row["ref"]};
const menu: Array<{label:string;view: View|"quit"}> = [
  {label:"Switch account",view:"switch"},{label:"Watch accounts",view:"watch"},
  {label:"Auto-switch view",view:"auto"},{label:"Add account",view:"add"},
  {label:"Disable / enable account",view:"toggle"},{label:"Remove account",view:"remove"},
  {label:"Theme",view:"theme"},{label:"Quit",view:"quit"}
];
const titles: Partial<Record<View,string>>=Object.fromEntries(menu.filter(x=>x.view!=="quit").map(x=>[x.view,x.label]));
const addIndex=menu.findIndex(x=>x.view==="add");
const accountViews: View[]=["switch","toggle","remove","add"];
function resetText(ms: number, now=Date.now()) {
  const minutes=Math.ceil((ms-now)/60_000);
  if (minutes<=0) return "reset time passed";
  const d=Math.floor(minutes/1440), h=Math.floor(minutes%1440/60), m=minutes%60;
  const at=new Date(ms).toLocaleString([],d?{month:"short",day:"numeric"}:{hour:"2-digit",minute:"2-digit"});
  return `resets in ${d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`} (${at})`;
}
function windowText(window?: Window) {
  if (!window || !Number.isFinite(window.usedPercent)) return "Not reported";
  return `${Math.round(window.usedPercent)}% used${window.resetAtMs ? " · " + resetText(window.resetAtMs) : ""}`;
}
export function quotaText(q?: Quota) {
  if(!q || (q.unavailable&&!q.fiveHour&&!q.weekly)) return "Quota unavailable";
  const stale=q.unavailable||Date.now()-q.observedAt>300_000;
  return `5h ${windowText(q.fiveHour)}   7d ${windowText(q.weekly)}${stale?"  (stale)":""}`;
}
export function Dashboard({api,initialView="home",initialNotice="",onLogin}:{
  api:Backend; initialView?:View; initialNotice?:string; onLogin:(r:LoginRequest)=>void;
}) {
  const app=useApp();
  const {stdout}=useStdout();
  const [view,setView]=useState<View>(initialView);
  const [index,setIndex]=useState(0);
  const [snapshot,setSnapshot]=useState<Snapshot>();
  const [quotas,setQuotas]=useState<Record<string,Quota>>({});
  const [theme,setTheme]=useState<Theme>("System");
  const [preview,setPreview]=useState<Theme>();
  const [target,setTarget]=useState<Row>();
  const [notice,setNotice]=useState(initialNotice);
  const [loading,setLoading]=useState(true);
  const [checking,setChecking]=useState(false);
  const [busy,setBusy]=useState(false);
  const [height,setHeight]=useState(stdout.rows||24);
  const changing=useRef(false);
  const mounted=useRef(true);
  const latest=useRef(0);
  async function refresh() {
    const gen=++latest.current;
    try {
      const s=await api.snapshot();
      if (mounted.current && gen===latest.current) setSnapshot(s);
    } catch {
      if (mounted.current && gen===latest.current) setNotice("Saved accounts could not be read. Check the Codex account store.");
    } finally {
      if (mounted.current && gen===latest.current) setLoading(false);
    }
  }
  useEffect(()=>{
    mounted.current=true;
    void refresh();
    void api.theme().then(t=>{if(mounted.current)setTheme(t);}).catch(()=>{});
    const resize=()=>setHeight(stdout.rows||24);
    stdout.on("resize",resize);
    return ()=>{mounted.current=false;stdout.off("resize",resize);};
  },[stdout,api]);
  useEffect(()=>{
    // An empty pool starts on Add account, the only action that can help.
    if(!loading&&view==="home"&&snapshot&&!snapshot.accounts.length) setIndex(addIndex);
  },[loading]);
  useEffect(()=>{
    if (view!=="watch"&&view!=="auto") return;
    const ctl=new AbortController();
    let querying=false;
    const observe=async()=>{
      if(querying||ctl.signal.aborted)return;
      querying=true;
      try {
        await refresh();
        if(view==="watch"&&!ctl.signal.aborted) {
          setChecking(true);
          const found=await api.quotas(ctl.signal);
          if(!ctl.signal.aborted) setQuotas(old=>Object.fromEntries(Object.entries(found).map(([id,q])=>
            [id,q.unavailable&&old[id]?{...old[id],unavailable:true}:q])));
        }
      } catch {
        if(!ctl.signal.aborted)setNotice("Usage refresh unavailable. Cached readings are still shown.");
      } finally {querying=false;if(!ctl.signal.aborted)setChecking(false);}
    };
    void observe();
    const timer=setInterval(()=>void observe(),view==="watch"?60_000:5_000);
    return ()=>{ctl.abort();clearInterval(timer);};
  },[view,api]);

  const active=preview??theme;
  const accent=active==="Light"?"#164c90":active==="Dark"?"#7dd3fc":"green";
  const background=active==="Light"?"#f0f4f8":active==="Dark"?"#101820":undefined;
  const foreground=active==="Light"?"#162333":active==="Dark"?"#e2e8f0":undefined;
  const accounts=snapshot?.accounts??[];
  function go(next: View,pos=0) {
    setIndex(pos);
    setPreview(next==="theme"?themes[pos]:undefined);
    setTarget(undefined);
    setView(next);
    setNotice("");
    // Pickers act on the current pool, which may have changed since the last read.
    if(accountViews.includes(next)) void refresh();
  }
  async function change(action:Operation,row?:Row) {
    if (changing.current) return;
    changing.current=true;
    setBusy(true);
    setNotice("Saving…");
    try {
      await api.change(action,row?.ref);
      await refresh();
      setTarget(undefined);
      if(action==="remove" || action==="switch") {setView("home");setIndex(0);}
      setNotice(action==="auto"?"Automatic selection is on.":
        action==="switch"?`Pinned ${rowLabel(row!)}.`:
        action==="remove"?"Saved account removed. Its chats are still in Codex.":
        action==="enable"?"Account enabled.":"Account disabled.");
    } catch(error) {
      const message=error instanceof Error ? error.message : "";
      setNotice(/^(The selected account|That account|There are no saved|Account selection state|Could not save the account)/.test(message)
        ? message : "Could not save the account change.");
      // Show the current entries so the user can choose again.
      void refresh();
    }
    finally {changing.current=false;setBusy(false);}
  }
  let choices: string[];
  if(view==="home") choices=menu.map(x=>x.label);
  else if(view==="auto") choices=[snapshot?.mode==="automatic"?"Automatic selection is on":"Use automatic selection"];
  else if(view==="theme") choices=[...themes];
  else if(view==="confirm") choices=["Cancel","Remove saved account"];
  else if(view==="add") choices=["Add new account",...accounts.map(a=>`Sign in again · ${rowLabel(a)}`)];
  else if(view==="watch") choices=[];
  else choices=accounts.map(a=>rowLabel(a)+" · "+(view==="toggle"?(a.enabled?"Disable":"Enable"):a.health));
  const selected=Math.max(0,Math.min(index,choices.length-1));
  const page=Math.max(3,height-9);
  const start=Math.max(0,Math.min(selected,Math.max(0,choices.length-page)));
  useInput((input,k)=>{
    if(changing.current) return;
    if(k.escape) {if(view==="confirm") go("remove");else if(view!=="home") go("home");return;}
    if(view==="home"&&input==="q"){app.exit();return;}
    if(view==="watch"&&(k.upArrow||k.downArrow)){
      setIndex(i=>Math.max(0,Math.min(i+(k.downArrow?1:-1),accounts.length-1)));return;
    }
    if(k.upArrow||k.downArrow) {
      if(!choices.length)return;
      const i=(selected+(k.downArrow?1:choices.length-1))%choices.length;
      setIndex(i);
      if(view==="theme") setPreview(themes[i]);
      return;
    }
    if(!k.return||!choices.length)return;
    if(view==="home"){
      const dest=menu[selected].view;
      if(dest==="quit")app.exit();else go(dest,dest==="theme"?themes.indexOf(theme):0);
    } else if(view==="theme"){
      changing.current=true;
      setBusy(true);
      const chosen=themes[selected];
      void api.setTheme(chosen).then(()=>{setTheme(chosen);go("home");setNotice("Theme saved.");})
        .catch(()=>setNotice("Could not save the theme."))
        .finally(()=>{changing.current=false;setBusy(false);});
    } else if(view==="auto"){
      if(snapshot?.mode==="pinned")void change("auto");
    } else if(view==="add"){
      const selectedAccount=selected===0?undefined:accounts[selected-1];
      if(selected>0&&!selectedAccount)return;
      onLogin({target:selectedAccount?.ref});
      app.exit();
    } else if(view==="confirm"){
      if(selected===0)go("remove");
      else if(target)void change("remove",target);
    } else {
      const row=accounts[selected];
      if(!row)return;
      if(view==="switch")void change("switch",row);
      if(view==="toggle")void change(row.enabled?"disable":"enable",row);
      if(view==="remove"){setTarget(row);setIndex(0);setView("confirm");setNotice("");}
    }
  });
  const watchPage=Math.max(1,Math.floor((height-6)/3));
  const watchStart=Math.max(0,Math.min(index,Math.max(0,accounts.length-watchPage)));
  return <Box flexDirection="column" backgroundColor={background}>
    <Text bold color={accent}>{view==="home"?"Codex Swap":titles[view]??"Remove account"}</Text>
    <Text color={foreground} wrap="truncate">{accounts.length} saved {accounts.length===1?"account":"accounts"} · {snapshot?.mode==="pinned"?"Pinned":"Automatic"}</Text>
    {view==="home"||view==="auto"?<>
      <Text color={foreground} wrap="truncate">Selected {snapshot?.selected?rowLabel(snapshot.selected):"—"}</Text>
      <Text color={foreground} wrap="truncate">Last routed {snapshot?.lastRouted?rowLabel(snapshot.lastRouted):"—"}</Text>
    </>:null}
    {view==="auto"&&snapshot?.reason?<Text dimColor wrap="truncate">{snapshot.reason}</Text>:null}
    {view==="auto"&&accounts.filter(a=>a.health!=="Ready").slice(0,Math.max(1,height-10))
      .map(a=><Text color={foreground} key={key(a.ref)+a.slot} wrap="truncate">{rowLabel(a)} · {a.health}</Text>)}
    {view==="confirm"&&target?<Text color={foreground} wrap="truncate">Remove {rowLabel(target)}?</Text>:null}
    {loading?<Text dimColor>Reading saved accounts…</Text>:null}
    {!loading&&!accounts.length&&(view==="home"||!choices.length)?<Text color={foreground}>No saved accounts. Choose Add account.</Text>:null}
    {view==="watch"&&checking?<Text dimColor>Checking usage…</Text>:null}
    {view==="watch"?accounts.slice(watchStart,watchStart+watchPage).map(a=>{
      const live=quotas[key(a.ref)], cached=snapshot?.quotas[key(a.ref)];
      const quota=live?.unavailable && !live.fiveHour && !live.weekly && cached ? {...cached,unavailable:true} : live??cached;
      const unavailable=!quota || (quota.unavailable&&!quota.fiveHour&&!quota.weekly);
      const stale=!unavailable&&(quota.unavailable||Date.now()-quota.observedAt>300_000);
      return <React.Fragment key={key(a.ref)+a.slot}>
        <Text color={foreground} wrap="truncate">{rowLabel(a)} · {a.health}</Text>
        <Text color={foreground} wrap="truncate">  {unavailable?"Quota unavailable":"5h "+windowText(quota.fiveHour)+(stale?" (stale)":"")}</Text>
        <Text color={foreground} wrap="truncate">  {unavailable?"":"7d "+windowText(quota.weekly)+(stale?" (stale)":"")}</Text>
      </React.Fragment>;
    }):choices.slice(start,start+page).map((c,i)=><Text key={i} wrap="truncate"
      color={selected===start+i?accent:foreground} bold={selected===start+i}>
      {selected===start+i?"> ":"  "}{c}
    </Text>)}
    {notice?<Text wrap="truncate" color={busy?accent:undefined}>{notice}</Text>:null}
    <Text dimColor>↑ ↓ {view==="watch"?"scroll":"move"} · {view==="watch"?"Esc back":"Enter select · "+(view==="home"?"q quit":"Esc back")}</Text>
  </Box>;
}
