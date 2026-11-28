// Compatibility adapter for the pinned MIT-licensed upstream router and sign-in flow.
// Loads in managed child processes only. The installed dependency stays intact.
import * as nodeModule from "node:module";
import {dirname,join} from "node:path";
import {pathToFileURL} from "node:url";

const require=nodeModule.createRequire(import.meta.url);
const packageJson=require("codex-multi-auth/package.json") as {version:string};
const root=dirname(require.resolve("codex-multi-auth/package.json"));
const launcher=pathToFileURL(join(root,"scripts/codex.js")).href;
const loginFlow=pathToFileURL(join(root,"dist/lib/codex-manager/login-flow.js")).href;

function patch(input:string,edits:Array<[from:string,to:string]>):string {
  let code=input.replaceAll("\r\n","\n");
  for(const [from,to] of edits) {
    if(code.split(from).length!==2) throw Error("Unsupported Codex router build.");
    code=code.replace(from,()=>to);
  }
  return code;
}

export function adaptLauncher(input:string):string {
  return patch(input,[
    ['const resumeProvider = resolveResumeSessionProvider(rawArgs, baseContext.env);',
      'const resumeProvider = await indexedProvider(rawArgs, baseContext.env);'],
    ['detachOnExit: true,\n\t\t\tuseCanonicalHome: true,\n\t\t\tproviderId:',
      'detachOnExit: false,\n\t\t\tuseCanonicalHome: true,\n\t\t\tproviderId:'],
    ['`openai_base_url=${configTomlModule.tomlStringLiteral(proxyBaseUrl)}`,',
      '`openai_base_url=${configTomlModule.tomlStringLiteral(proxyBaseUrl)}`,\n\t\t\t\'model_provider="openai"\','],
    ['return upstreamBaseUrl\n\t\t? { clientApiKey, upstreamBaseUrl }',
      'return upstreamBaseUrl\n\t\t? { clientApiKey, upstreamBaseUrl, nativeOpenai: true }'],
    [': { clientApiKey };', ': { clientApiKey, nativeOpenai: true };'],
    ['repairCodexSessionIndex(resolveCodexHomeDir(baseEnv));',
      '// The shared SQLite catalog also contains compressed rollouts.'],
    ['if (hasNativeAppBinding(process.env)) {\n        const forced',
      'if (hasNativeAppBinding(process.env)) {\n        console.error("A desktop router binding conflicts with Codex Swap. Use the official Codex command for that binding.");\n        return 1;\n        const forced'],
    ['if (!enabled) {\n\t\tif (requireConfiguredUpstream)',
      'if (!enabled) {\n\t\tif (true)'],
    ['if (!configTomlModule) {\n\t\tif (requireConfiguredUpstream)',
      'if (!configTomlModule) {\n\t\tif (true)'],
    ['const CODEX_ROOT_COMMANDS = new Set([', 'const CODEX_ROOT_COMMANDS = new Set(["agents","queue","migrate-nfs-db",'],
    // Codex Swap's install-setup opt-out is for the router's manager children, not for
    // Codex, where npm would read it and skip lifecycle scripts in the user's project.
    ['const childEnv = captureOutput\n\t\t\t\t? withCiKnownForwardedCodexLogSilencers(env)\n\t\t\t\t: env;',
      'const { npm_config_ignore_scripts: _installOptOut, ...childEnv } = captureOutput\n\t\t\t\t? withCiKnownForwardedCodexLogSilencers(env)\n\t\t\t\t: env;'],
    ['const id = await pickResumeThread({ ...pickerRequest, codexBin: realCodexBin });',
      'const { npm_config_ignore_scripts: _installOptOut, ...pickerEnv } = process.env;\n\t\t\t\tconst id = await pickResumeThread({ ...pickerRequest, codexBin: realCodexBin, env: pickerEnv });'],
    // Codex Swap pins the router, so upgrade advice for a global install does not apply.
    ['function shouldRunStartupUpdateNotice(rawArgs, normalizedArgs) {',
      'function shouldRunStartupUpdateNotice(rawArgs, normalizedArgs) {\n\tif (process.env.CODEX_SWAP_LAUNCH === "1") return false;'],
    ['const forwardArgs = [...forcedAccount.forwardArgs];', `const forwardArgs = [...forcedAccount.forwardArgs];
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
    }`],
    ['function readRolloutSessionMeta(path) {', `async function indexedProvider(args, env) {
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
  function readRolloutSessionMeta(path) {`],
  ]);
}

// --preserve-selection and --account skip the manager's own dashboard, so a cancelled
// sign-in method prompt must exit like upstream's other explicit-mode cancel paths
// instead of re-entering the same prompt.
export function adaptLoginFlow(input:string):string {
  return patch(input,[
    ['if (signInMode === "cancel") {\n                if (existingCount > 0) {',
      'if (signInMode === "cancel") {\n                if (!explicitSignInMode && existingCount > 0) {'],
  ]);
}

const adapters=new Map([[launcher,adaptLauncher],[loginFlow,adaptLoginFlow]]);

// Managed Codex inherits NODE_OPTIONS, so this module also loads into every Node
// process Codex starts in the user's project. Stay inert there: registerHooks is
// read at runtime because a static import fails to link before Node 22.15.
if (process.env.CODEX_SWAP_LAUNCH==="1" && typeof nodeModule.registerHooks==="function") {
  if(packageJson.version!=="2.26.2") throw Error("Unsupported account router version.");
  nodeModule.registerHooks({
    load(url,context,next) {
      const loaded=next(url,context);
      const adapt=adapters.get(url);
      if(!adapt) return loaded;
      const source=typeof loaded.source==="string"?loaded.source:loaded.source?Buffer.from(loaded.source as Uint8Array).toString("utf8"):"";
      return {...loaded,source:adapt(source)};
    },
  });
}
