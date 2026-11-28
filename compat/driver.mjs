// Test oracle driver. Runs one operation of the pinned codex-multi-auth release and prints JSON.
// Usage: node driver.mjs < {"op": "...", ...}. Only tests/oracle.py calls this, with a temporary
// HOME, CODEX_HOME and CODEX_MULTI_AUTH_DIR, so upstream never touches real account storage.
import {createRequire} from "node:module";
import {dirname, join} from "node:path";
import {pathToFileURL} from "node:url";

const require = createRequire(import.meta.url);
const root = dirname(require.resolve("codex-multi-auth/package.json"));
const lib = (path) => import(pathToFileURL(join(root, "dist/lib", path)).href);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function storage() {
  const s = await lib("storage.js");
  s.setStoragePath(null);
  return s;
}

const ops = {
  async version() {
    return {version: require("codex-multi-auth/package.json").version};
  },
  async record_id({account}) {
    const m = await lib("storage/record-identity.js");
    return {derived: m.deriveAccountRecordId(account), resolved: m.resolveAccountRecordId(account)};
  },
  async paths() {
    const m = await lib("runtime-paths.js");
    const s = await storage();
    return {multiAuthDir: m.getCodexMultiAuthDir(), codexHome: m.getCodexHomeDir(), storagePath: s.getStoragePath()};
  },
  async normalize({data}) {
    const s = await storage();
    return {result: s.normalizeAccountStorage(data) ?? null};
  },
  async load() {
    const s = await storage();
    return {result: (await s.loadAccounts()) ?? null};
  },
  async save({data}) {
    const s = await storage();
    await s.saveAccounts(data);
    return {saved: true};
  },
  // Each transaction re-reads the pool under the shared lock and bumps affinityGeneration once.
  async increment({times}) {
    const s = await storage();
    for (let i = 0; i < times; i++) {
      await s.withAccountStorageTransaction(async (current, persist) => {
        const next = structuredClone(current);
        next.affinityGeneration = (next.affinityGeneration ?? 0) + 1;
        await persist(next);
      });
    }
    return {done: times};
  },
  // Holds the pool lock for `ms`, announcing it on stdout so the caller can contend for it.
  async hold({ms}) {
    const s = await storage();
    await s.withAccountStorageTransaction(async () => {
      process.stdout.write("LOCKED\n");
      await sleep(ms);
    });
    return {released: true};
  },
};

let input = "";
for await (const chunk of process.stdin) input += chunk;
const request = JSON.parse(input);
const op = ops[request.op];
if (!op) throw Error(`Unknown oracle op: ${request.op}`);
process.stdout.write(JSON.stringify(await op(request)) + "\n");
