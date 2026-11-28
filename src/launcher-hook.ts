// Compatibility adapter for the pinned MIT-licensed upstream launcher.
// Loads in managed child processes only. The installed dependency stays intact.
import {registerHooks,createRequire} from "node:module";
import {dirname,join} from "node:path";
import {pathToFileURL} from "node:url";

const require=createRequire(import.meta.url);
const packageJson=require("codex-multi-auth/package.json") as {version:string};
const launcher=pathToFileURL(join(dirname(require.resolve("codex-multi-auth/package.json")),"scripts/codex.js")).href;

export function adaptLauncher(input:string):string {
  let code=input.replaceAll("\r\n","\n");
  const replace=(from:string,to:string)=>{
    if(code.split(from).length!==2) throw Error("Unsupported Codex router build.");
    code=code.replace(from,()=>to);
  };
  replace('const resumeProvider = resolveResumeSessionProvider(rawArgs, baseContext.env);',
    'const resumeProvider = await indexedProvider(rawArgs, baseContext.env);');
  replace('detachOnExit: true,\n\t\t\tuseCanonicalHome: true,\n\t\t\tproviderId:',
    'detachOnExit: false,\n\t\t\tuseCanonicalHome: true,\n\t\t\tproviderId:');
  replace('`openai_base_url=${configTomlModule.tomlStringLiteral(proxyBaseUrl)}`,',
    '`openai_base_url=${configTomlModule.tomlStringLiteral(proxyBaseUrl)}`,\n\t\t\t\'model_provider="openai"\',');
  replace('return upstreamBaseUrl\n\t\t? { clientApiKey, upstreamBaseUrl }',
    'return upstreamBaseUrl\n\t\t? { clientApiKey, upstreamBaseUrl, nativeOpenai: true }');
  replace(': { clientApiKey };', ': { clientApiKey, nativeOpenai: true };');
  replace('repairCodexSessionIndex(resolveCodexHomeDir(baseEnv));',
    '// The shared SQLite catalog also contains compressed rollouts.');
  replace('if (hasNativeAppBinding(process.env)) {\n        const forced',
    'if (hasNativeAppBinding(process.env)) {\n        console.error("A desktop router binding conflicts with Codex Swap. Use the official Codex command for that binding.");\n        return 1;\n        const forced');
  replace('if (!enabled) {\n\t\tif (requireConfiguredUpstream)',
    'if (!enabled) {\n\t\tif (true)');
  replace('if (!configTomlModule) {\n\t\tif (requireConfiguredUpstream)',
    'if (!configTomlModule) {\n\t\tif (true)');
  replace('const CODEX_ROOT_COMMANDS = new Set([', 'const CODEX_ROOT_COMMANDS = new Set(["agents","queue","migrate-nfs-db",');
  replace('const forwardArgs = [...forcedAccount.forwardArgs];', `const forwardArgs = [...forcedAccount.forwardArgs];
    const rootCommand = findForwardedCommand(forwardArgs)?.command;
    const options = [];
    for (let i = 0; i < forwardArgs.length && forwardArgs[i] !== "--"; i++) {
      if (!forwardArgs[i]?.startsWith("-")) continue;
      options.push(forwardArgs[i]);
      i = skipOptionValueSpan(forwardArgs, i);
    }
    if ((rootCommand && !["resume","fork"].includes(rootCommand))
        || options.some(a => /^(?:--remote(?:-auth-token-env)?|--oss|--local-provider)(?:=|$)/.test(a))
        || forcedAccount.forwardArgs.length !== rawArgs.length) {
      console.error("Use Codex Swap run for local interactive sessions, resume, and fork. Other commands belong to codex.");
      return 2;
    }`);
  replace('function readRolloutSessionMeta(path) {', `async function indexedProvider(args, env) {
    const command = findForwardedCommand(args);
    if (!command || !["resume","fork"].includes(command.command) || args.includes("--last")) return "openai";
    const at = findRootPositional(args, command.index + 1).index;
    const id = at === null ? "" : args[at];
    if (!/^[0-9a-f]{8}-[0-9a-f-]{27,}$/i.test(id)) return "openai";
    const { DatabaseSync } = await import("node:sqlite");
    const path = join(env.CODEX_SQLITE_HOME || resolveCodexHomeDir(env), "state_5.sqlite");
    if (!existsSync(path)) return "openai";
    const db = new DatabaseSync(path, { readOnly: true });
    try {
      const provider = db.prepare("SELECT model_provider FROM threads WHERE id=?").get(id)?.model_provider;
      if (!provider || provider === "openai") return "openai";
      if (provider === RUNTIME_ROTATION_PROXY_PROVIDER_ID) return provider;
      throw Error("This conversation uses a different provider. Open it with the official codex command.");
    } finally { db.close(); }
  }
  function readRolloutSessionMeta(path) {`);
  return code;
}

if (process.env.CODEX_SWAP_LAUNCH==="1") {
  if(packageJson.version!=="2.26.2") throw Error("Unsupported account router version.");
  registerHooks({
    load(url,context,next) {
      const loaded=next(url,context);
      if(url!==launcher) return loaded;
      const source=typeof loaded.source==="string"?loaded.source:loaded.source?Buffer.from(loaded.source as Uint8Array).toString("utf8"):"";
      return {...loaded,source:adaptLauncher(source)};
    },
  });
}
