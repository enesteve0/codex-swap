/* Test a packed install with the real OS npm command and a private prefix. */
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {mkdtempSync,mkdirSync,rmSync,readFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
const tmp=mkdtempSync(join(tmpdir(),"codex-swap-install-"));
const {version}=JSON.parse(readFileSync("package.json","utf8"));
const npmArgs=args=>process.platform==="win32" ?
  [process.env.ComSpec||"cmd.exe",["/d","/s","/c","npm",...args]] : ["npm",args];
function npm(args, cwd) {
  const [bin,argv]=npmArgs(args);
  return execFileSync(bin,argv,{cwd,encoding:"utf8",timeout:120_000,windowsHide:true});
}
try {
  const source=resolve(".");
  const home=join(tmp,"home");
  mkdirSync(home);
  // Pack inside the temp directory. The npm CLI path arguments below are relative.
  const expected=JSON.parse(npm(["pack","--json","--dry-run","--ignore-scripts"],source))[0];
  for(const file of expected.files)
    assert.match(file.path,/^(?:dist\/(?:[\w-]+\.(?:js|map))|README\.md|LICENSE|NOTICE\.md|package\.json)$/);
  const packed=JSON.parse(npm(["pack","--json","--ignore-scripts","--pack-destination",tmp],source))[0];
  npm(["install","--ignore-scripts","--no-audit","--no-fund","./"+packed.filename],tmp);
  const entry=join(tmp,"node_modules","codex-swap-tui","dist","cli.js");
  const bin=join(tmp,"node_modules",".bin");
  const ver=process.platform==="win32"
    ? execFileSync(process.env.ComSpec||"cmd.exe",["/d","/s","/c","codex-swap.cmd","--version"],{cwd:bin,encoding:"utf8"})
    : execFileSync(join(bin,"codex-swap"),["--version"],{encoding:"utf8"});
  assert.equal(ver.trim(),"codex-swap "+version);
  const output=execFileSync(process.execPath,[entry,"list","--json"],{
    encoding:"utf8",env:{...process.env,CODEX_HOME:home,CODEX_MULTI_AUTH_DIR:join(home,"pool")},
  });
  assert.deepEqual(JSON.parse(output).accounts,[]);
  assert.match(readFileSync(join(tmp,"node_modules","codex-swap-tui","package.json"),"utf8"),/"codex-swap":/);
  console.log("Pack allowlist, isolated installation, and empty-home commands verified.");
} finally {
  rmSync(tmp,{recursive:true,force:true,maxRetries:3});
}
