// Semantic checks of a patched ChatGPT/Codex bundle, read from the archive itself.
// Usage: node tests/fragments.js [app.asar]
// Run standalone (exit 1 on failure) or via `gptcloser verify --deep`.
const fs = require("fs");

const bundle = process.argv[2] || "/usr/lib/chatgpt/resources/app.asar";
const CHUNK = "/.vite/build/early-bootstrap-916-0458cb84703c8c0c.js";
const HOST = "/.vite/build/app-server-host.js";

const asar = fs.readFileSync(bundle);
const jl = asar.readUInt32LE(12);
const baseRaw = 16 + jl;
const base = baseRaw + ((4 - (baseRaw % 4)) % 4);
const hdr = JSON.parse(asar.slice(16, 16 + jl).toString("utf8"));

function walk(node, prefix, out = []) {
  for (const [name, v] of Object.entries(node.files)) {
    const p = prefix + "/" + name;
    if (v.files) walk(v, p, out);
    else out.push([p, v]);
  }
  return out;
}
const entries = Object.fromEntries(walk(hdr, ""));
function read(p) {
  const m = entries[p];
  if (!m) throw new Error(`missing archive entry ${p}`);
  const off = base + Number(m.offset);
  return asar.slice(off, off + Number(m.size)).toString("utf8");
}

const chunk = read(CHUNK);
const host = read(HOST);
let pass = 0;
const failures = [];
const check = (name, cond) => {
  if (cond) { pass++; console.log("  ok   " + name); }
  else { failures.push(name); console.log("  FAIL " + name); }
};

// A) the X-close predicate must require an in-flight job (process.J / process.A)
const mA = chunk.match(/function eNw\(\)\{return[^}]*\}/);
check("A: tray-hide predicate found", !!mA);
if (mA) {
  const body = mA[0].slice(mA[0].indexOf("{") + 1, -1).replace(/^return /, "");
  const pred = new Function("eNg", "eNd", "process", `return (${body});`);
  const ev = (trayReady, J, A) => pred(true, { isReady: () => trayReady }, { J, A });
  console.log("A) X-close predicate");
  check("tray ready, no job        -> close quits", !ev(true, undefined, undefined));
  check("tray ready, server job    -> hide to tray", !!ev(true, true, undefined));
  check("tray ready, web-app job   -> hide to tray", !!ev(true, undefined, true));
  check("tray not ready, job on    -> no hide (quit)", !ev(false, true, true));
}

// B) the web app's tray payload (runningThreads) feeds process.A
const mB = chunk.match(/setTrayThreads:e=>\{try\{[^]*?\}catch\{\};/);
check("B: tray-thread snippet found", !!mB);
if (mB) {
  const body = mB[0].replace(/^setTrayThreads:e=>\{/, "").replace(/\};$/, "}");
  const apply = new Function("e", "process", body);
  const P = {};
  console.log("B) web-app runningThreads signal");
  apply({ trayMenuThreads: { runningThreads: [{ path: "/a" }] } }, P);
  check("one running thread -> A true", P.A === true);
  apply({ trayMenuThreads: { runningThreads: [] } }, P);
  check("no running thread  -> A false", P.A === false);
  let threw = false;
  try { apply(undefined, P); } catch { threw = true; }
  check("malformed payload tolerated", !threw && P.A === false);
}

// C) app-server turn notifications feed process.J
const mC = host.match(/notifyInternalNotificationHandlers\(e,t\)\{try\{[^]*?\}catch\{\};for\(let\[r,n\]of\(/);
check("C: turn-notification snippet found", !!mC);
if (mC) {
  const body = mC[0].slice("notifyInternalNotificationHandlers(e,t){".length,
                            -"for(let[r,n]of(".length);
  const apply = new Function("e", "process", body);
  const Q = {};
  console.log("C) app-server turn signal");
  apply({ method: "turn/started", params: { turn: { id: "u1" } } }, Q);
  check("turn/started -> J true", Q.J === true);
  apply({ method: "item/agentMessage/delta", params: {} }, Q);
  check("unrelated notification keeps J", Q.J === true);
  apply({ method: "turn/completed", params: { turn: { id: "u1" } } }, Q);
  check("turn/completed -> J false", Q.J === false);
  let threw = false;
  try { apply(null, Q); } catch { threw = true; }
  check("null notification tolerated", !threw && Q.J === false);
}

// Layout invariants: the runtime resolves app.asar by baked absolute offsets, so the
// patched archive must keep its exact size and every entry's offset/size.
const dataEnd = Math.max(...Object.values(entries)
  .filter((m) => m.offset !== undefined)
  .map((m) => Number(m.offset) + Number(m.size)));
console.log("layout");
check("data section ends at EOF", base + dataEnd === asar.length);
check("package.json still resolvable", (() => {
  try { JSON.parse(read("/package.json")); return true; } catch { return false; }
})());

console.log(`\n${pass} passed, ${failures.length} failed`);
if (failures.length) {
  console.error("failed: " + failures.join("; "));
  process.exit(1);
}
