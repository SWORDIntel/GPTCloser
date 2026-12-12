# GPTCloser

**Make the X button close it.** The ChatGPT/Codex desktop app on Linux never quits from
the window controls: its close handler hides the last window to the tray whenever a tray
icon exists, so the process outlives the window, gets restored at the next login, and any
`Ctrl+Q` muscle memory just parks it in the tray.

GPTCloser patches the app bundle so X does the obvious thing:

* **no job running → X closes the app** (real quit, through the normal `app.quit()` drain);
* **job running → X minimises the window to the taskbar** — visible, one click to restore,
  and the turn keeps running. It no longer disappears into the tray.

```
window X ──► WindowManager.on("close")
                └─ eNw()  (canHideLastWindowToTray)
                     ├─ process.J || process.A  ──► turn/started, turn/completed   (app-server)
                     │                              runningThreads                (web app)
                     ├─ true  ──► e.preventDefault()  ──► win.minimize()  (taskbar)
                     └─ false ──► window closes ──► window-all-closed ──► app.quit()
```

```bash
./gptcloser.py status            # bundle, versions, state, pin, managed backup
./gptcloser.py patch             # apply (sudo only for the final file swap)
./gptcloser.py patch --dry-run   # build + verify, install nothing
./gptcloser.py verify --deep     # re-check the installed bundle (29 semantic checks)
./gptcloser.py revert            # restore the pristine bundle from /var/backups/gptcloser
./gptcloser.py reanchor          # derive anchors for a new build, add its pin
python3 tests/test_gptcloser.py  # 32 offline tests against synthetic archives
```

```
$ ./gptcloser.py status
bundle   /usr/lib/chatgpt/resources/app.asar
package  chatgpt 26.1209.21633
app      Codex 26.1209.21633
runtime  159.0.8154.59
size     27,863,425 bytes  sha256 561aef75548ec204…
state    patched
target   /.vite/build/early-bootstrap-916-0458cb84703c8c0c.js  4,733,144 B
target   /.vite/build/app-server-host.js  2,039,881 B
running  no
backup   /var/backups/gptcloser/app.asar.2f513b0d51c3.orig
support  pinned build ok (profile 26.1209.21633)
```

- **Pinned per build.** `pins.json` holds one profile per app version: target file sizes,
  pristine and patched SHA-256, and the exact anchors. An unpinned build is refused with a
  one-line reason instead of a half-applied patch; `--allow-unsupported-version` overrides
  deliberately (anchors and byte budget still apply).
- **Idempotent and reversible.** Re-running `patch` is a no-op; the pristine archive is
  kept at `/var/backups/gptcloser/app.asar.<sha12>.orig` and `revert` byte-restores it.
- **Refuses to patch a running app**, refuses unknown bundles, and verifies the result
  (size, layout, `node --check`, semantic tests) before touching the installed file.

## Taskbar or tray?

Minimise-to-taskbar is the default and needs no configuration — an environment variable
was tried first and dropped: it only reaches a desktop-launched app if the session manager
imports it, which is exactly the kind of "why doesn't it work" that isn't worth keeping.
The window state is also just better: a taskbar entry is restorable with one click, while
a tray hide leaves no visible handle at all.

The choice costs one word in `pins.json`, so a profile can opt back into tray-hide:

```json
{ "find":   "e.preventDefault(),F.hide();return}",
  "replace":"e.preventDefault(),F.minimize();return}"   //  ^^^^^^^^ -> "F.hide()" for tray
```

Then `./gptcloser.py revert && ./gptcloser.py patch`. The WM's own minimise button still
minimises the window while idle — that was never affected by any of this.

## Versioning: `pins.json`, `reanchor`, and the PR bot

Anchors are exact minified strings, so an app update invalidates them — a new release even
renames the chunk file (`early-bootstrap-916-<hash>.js`) and every minified identifier
(`eNw` → `eNb`). Nothing about that is hardcoded here:

* `pins.json` is the data: one profile per version, each with its own file paths, anchors,
  sizes and hashes.
* `reanchor` rediscovers the edit sites structurally — it locates
  `canHideLastWindowToTray:<fn>`, the `setTrayThreads` handler, the close action and
  `notifyInternalNotificationHandlers(...)` — then proves the result by patching a copy in
  memory, re-checking size/layout and running `node --check`, and records the profile.
* `.github/workflows/reanchor.yml` runs daily (and on demand): it downloads the newest
  `.deb` from OpenAI's public apt repo, extracts only `app.asar` (27 MB, not 1.6 GB), runs
  `reanchor --write`, patches a copy, deep-verifies it, and opens a PR that changes
  **only** `pins.json`. The bundle itself is never committed or uploaded.

```bash
tools/fetch_bundle.sh bundle                       # newest build in the public repo
VERSION=26.1209.21633 tools/fetch_bundle.sh bundle # or a specific one
```

Verified against two real builds: `26.1209.21633` (installed) and `26.1209.22210`
(re-anchored with no code change, patched, 29/29 semantic checks).

### When pins change under an installed bundle

A bundle patched by an older pins revision is `partial` (the new edit's anchor is still
pristine, the others are already applied), so re-patching in place is impossible by
design. Quit the app, then:

```bash
./gptcloser.py revert && ./gptcloser.py patch
```

## Why the patch is length-neutral

The runtime (`owl`, packaged Electron 159) resolves `app.asar` by **baked absolute
offsets**: it `pread()`s `package.json` at byte 27849243 instead of walking the header.
Shift the pack by even one byte and the app `exit(1)`s **silently** — before its first log
line, with no window and no stderr. So:

* added code is paid for by deleting trailing `//# sourceMappingURL` / `//# debugId` and
  blank lines *inside the same file*;
* every file keeps its exact size and offset, and the header JSON keeps its exact length
  (only the fixed-width SHA-256 integrity digests change);
* nothing is appended or relaid out. Repacking "faithfully" but growing the archive is
  exactly the failure mode this tool is built to avoid.

Per-file integrity digests are recomputed for tidiness, but they are **not enforced** on
this Linux build — deliberately corrupting one still runs.

## What it changes

| # | edit | effect |
|---|------|--------|
| A | `canHideLastWindowToTray` predicate | also requires `process.J \|\| process.A` (and it is the `window-all-closed` gate too) |
| B | `setTrayThreads` handler | `process.A` ← `runningThreads.length` from the web app |
| C | `notifyInternalNotificationHandlers` | `process.J` ← `turn/started` / `turn/completed` |
| M | close action (`preventDefault(),hide()`) | optional: `minimize()` (taskbar) instead of `hide()` (tray) |

## Limits

* `apt upgrade chatgpt` overwrites `app.asar`; the version pin will then refuse the new
  build until the bot's PR (or `reanchor` by hand) adds its profile.
* `process.J` is last-event, not per-thread: with two concurrent turns, the first
  completion clears it (the web app's `runningThreads` normally keeps the window hidden).
* The platform guard was dropped for byte budget, so on win32/darwin this predicate would
  also let idle X quit. Linux target.
* The "job running → minimise" branch is covered by semantic tests that execute the
  installed snippet with a stub window, not by an automated end-to-end run (that needs a
  real Codex turn on your account). The idle branch is verified live: X on a running app
  leaves zero processes behind.

## Layout

```
gptcloser.py             single-file CLI, stdlib only
pins.json                per-version profiles: anchors, sizes, hashes
tools/fetch_bundle.sh    download + extract app.asar from the public apt repo
tests/test_gptcloser.py  33 unittest cases on synthetic asar archives
tests/fragments.js       semantic checks read out of a real bundle (node)
.github/workflows/       daily re-anchor bot that opens a pins-only PR
```
