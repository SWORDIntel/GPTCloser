// Semantic checks of a patched ChatGPT/Codex bundle, driven by pins.json.
// Usage: node tests/fragments.js [app.asar] [pins.json]
// Run standalone (exit 1 on failure) or via `gptcloser verify --deep`.
//
// Every profile-specific detail (which files carry which edit, the minified identifier
// names in this build) comes from pins.json, so this works for any pinned version.
const fs = require("fs");
const path = require("path");

const bundle = process.argv[2] || "/usr/lib/chatgpt/resources/app.asar";
const pinsPath = process.argv[3] || path.join(__dirname, "..", "pins.json");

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

const pins = JSON.parse(fs.readFileSync(pinsPath, "utf8"));
const pkg = JSON.parse(read("/package.json"));
const profile = pins.profiles[pkg.version];
let pass = 0;
const failures = [];
const check = (name, cond) => {
  if (cond) { pass++; console.log("  ok   " + name); }
  else { failures.push(name); console.log("  FAIL " + name); }
};

console.log(`bundle ${bundle}\nversion ${pkg.version} ${pkg.description || ""}`);
if (!profile) {
  console.error(`no profile for version ${pkg.version} in ${pinsPath}`);
  process.exit(1);
}

const texts = {};
const textOf = (file) => (texts[file] ??= read(file));
const isPredicate = (e) => e.replace.startsWith("function ");
const isTray = (e) => e.replace.startsWith("setTrayThreads:");
const isNotify = (e) => e.replace.startsWith("notifyInternalNotificationHandlers(");

// Injection prefix shared by the tray and notification edits: `try{...}catch{};`
function injectedSnippet(replace) {
  const start = replace.indexOf("try{");
  const end = replace.indexOf("catch{}");
  if (start < 0 || end < 0) throw new Error("no injected try/catch block");
  return replace.slice(start, end + "catch{}".length);
}

for (const edit of profile.edits) {
  const text = textOf(edit.file);
  check(`edit applied in ${path.basename(edit.file)}`, text.includes(edit.replace) &&
        !text.includes(edit.find));
}

// A) the X-close predicate must require an in-flight job
const pred = profile.edits.find(isPredicate);
check("A: predicate edit present", !!pred);
if (pred) {
  const body = pred.replace.slice(pred.replace.indexOf("{") + 1, -1)
                          .replace(/^return /, "");
  const shape = body.match(
    /^([A-Za-z_$][\w$]*)&&([A-Za-z_$][\w$]*)\?\.isReady\(\)===!0&&\(process\.J\|\|process\.A\)$/);
  check("A: predicate shape recognised", !!shape);
  if (shape) {
    const fn = new Function(shape[1], shape[2], "process", `return (${body});`);
    const ev = (ready, J, A) => fn(true, { isReady: () => ready }, { J, A });
    console.log("A) X-close predicate");
    check("tray ready, no job        -> close quits", !ev(true, undefined, undefined));
    check("tray ready, server job    -> hide to tray", !!ev(true, true, undefined));
    check("tray ready, web-app job   -> hide to tray", !!ev(true, undefined, true));
    check("tray not ready, job on    -> no hide (quit)", !ev(false, true, true));
  }
}

// B) the web app's tray payload (runningThreads) feeds process.A
const tray = profile.edits.find(isTray);
check("B: tray-thread edit present", !!tray);
if (tray) {
  const arg = tray.replace.match(/^setTrayThreads:([A-Za-z_$][\w$]*)=>/);
  check("B: handler parameter recognised", !!arg);
  if (arg) {
    const apply = new Function(arg[1], "process", injectedSnippet(tray.replace));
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
}

// C) app-server turn notifications feed process.J
const notify = profile.edits.find(isNotify);
check("C: turn-notification edit present", !!notify);
if (notify) {
  const params = notify.replace.match(
    /^notifyInternalNotificationHandlers\(([A-Za-z_$][\w$]*),([A-Za-z_$][\w$]*)\)/);
  check("C: handler parameters recognised", !!params);
  if (params) {
    const apply = new Function(params[1], params[2], "process",
                               injectedSnippet(notify.replace));
    const Q = {};
    console.log("C) app-server turn signal");
    apply({ method: "turn/started", params: { turn: { id: "u1" } } }, {}, Q);
    check("turn/started -> J true", Q.J === true);
    apply({ method: "item/agentMessage/delta", params: {} }, {}, Q);
    check("unrelated notification keeps J", Q.J === true);
    apply({ method: "turn/completed", params: { turn: { id: "u1" } } }, {}, Q);
    check("turn/completed -> J false", Q.J === false);
    let threw = false;
    try { apply(null, {}, Q); } catch { threw = true; }
    check("null notification tolerated", !threw && Q.J === false);
  }
}

// M) optional close-to-taskbar action (a profile may instead keep hide() for tray-hide)
const mini = profile.edits.find((e) => /\.minimize\(\);return\}$/.test(e.replace) ||
                                    /\.hide\(\);return\}$/.test(e.replace));
if (mini) {
  const shape = mini.replace.match(
    /^([A-Za-z_$][\w$]*)\.preventDefault\(\),([A-Za-z_$][\w$]*)\.(minimize|hide)\(\);return\}$/);
  check("M: close action edit present", true);
  check("M: close action shape recognised", !!shape);
  if (shape) {
    const action = shape[3];
    const expr = mini.replace.replace(/;return\}$/, "");
    const run = new Function(shape[1], shape[2], expr);
    const win = {
      calls: [],
      preventDefault() {},
      minimize() { this.calls.push("minimize"); },
      hide() { this.calls.push("hide"); },
    };
    console.log("M) close action");
    run(win, win);
    check(`close-with-job calls ${action}()`, win.calls.at(-1) === action);
    check("close-with-job never quits the process", !win.calls.includes("quit") &&
          !win.calls.includes("destroy"));
  }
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
for (const [file, size] of Object.entries(profile.targets)) {
  check(`${path.basename(file)} size matches pin`, Number(entries[file].size) === size);
}

console.log(`\n${pass} passed, ${failures.length} failed`);
if (failures.length) {
  console.error("failed: " + failures.join("; "));
  process.exit(1);
}
