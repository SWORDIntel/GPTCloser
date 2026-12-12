# GPTCloser

**Make the X button close it.** The ChatGPT/Codex desktop app on Linux never quits from
the window controls: its close handler hides the last window to the tray whenever a tray
icon exists, so the process outlives the window, gets restored at the next login, and any
`Ctrl+Q` muscle memory just parks it in the tray.

GPTCloser patches the app bundle so **X quits when nothing is running and still hides to
the tray while a Codex turn is in flight** — closing mid-job never kills your work.

```
window X ──► WindowManager.on("close")
                └─ eNw()  (canHideLastWindowToTray)
                     ├─ process.J || process.A  ──► turn/started, turn/completed   (app-server)
                     │                              runningThreads                (web app)
                     ├─ true  ──► e.preventDefault(); win.hide()      job running
                     └─ false ──► window closes ──► window-all-closed ──► app.quit()
```

**Pinned to one build.** gptcloser 1.1.0 only works on `chatgpt 26.1209.21633` / runtime
`159.0.8154.59`: app version, runtime, both target file sizes and the pristine bundle
hash (`2f513b0d…`) must all match, or the run is refused before anything is written.
`--allow-unsupported-version` overrides deliberately — the anchors and byte budget are
still enforced. After an app update the anchors are dead until `PROFILE` and the edit
strings are refreshed for the new build.

```bash
./gptcloser.py status            # bundle, versions, state, pin, managed backup
./gptcloser.py patch             # apply (sudo only for the final file swap)
./gptcloser.py patch --dry-run   # build + verify, install nothing
./gptcloser.py verify --deep     # re-check the installed bundle (node semantic tests)
./gptcloser.py revert            # restore the pristine bundle from /var/backups/gptcloser
python3 tests/test_gptcloser.py  # 22 offline tests against synthetic archives
```

```
$ ./gptcloser.py status
bundle   /usr/lib/chatgpt/resources/app.asar
package  chatgpt 26.1209.21633
app      Codex 26.1209.21633
runtime  159.0.8154.59
size     27,863,425 bytes  sha256 9afb155589a93dc4…
state    patched
target   /.vite/build/early-bootstrap-916-0458cb84703c8c0c.js  4,733,144 B
target   /.vite/build/app-server-host.js  2,039,881 B
running  no
backup   /var/backups/gptcloser/app.asar.2f513b0d51c3.orig
support  pinned build ok (ascribed 26.1209.21633)
```

- **Version-gated.** A different app build is refused with a one-line reason instead of a
  half-applied patch; `status` shows whether the installed bundle is the pinned one.
- **Idempotent and reversible.** Re-running `patch` is a no-op; the pristine archive is
  kept at `/var/backups/gptcloser/app.asar.<sha12>.orig` and `revert` byte-restores it.
- **Refuses to patch a running app**, refuses unknown bundles, and verifies the result
  (size, layout, `node --check`, semantic tests) before touching the installed file.
- **Reproducible.** On the verified 26.1209.21633 bundle it emits a byte-identical
  archive to the hand-checked patch — no guesswork about which bytes moved.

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

| # | file | edit |
|---|------|------|
| A | `.vite/build/early-bootstrap-916-*.js` | `eNw()` (the tray-hide predicate, also the `window-all-closed` gate) additionally requires `process.J \|\| process.A` |
| B | same | `setTrayThreads` records `process.A = !!e.trayMenuThreads?.runningThreads?.length` |
| C | `.vite/build/app-server-host.js` | `notifyInternalNotificationHandlers` records `process.J` from `turn/started` / `turn/completed` |

Pinned in `PROFILE` (`gptcloser.py`): package version, runtime version, both target file
sizes, and the SHA-256 of the pristine and patched archives.

## Limits

* `apt upgrade chatgpt` overwrites `app.asar` and the patch is gone — and the version pin
  will refuse the new build until this tool is updated for it, by design.
* Turn tracking is last-event, not per-thread: with two concurrent turns, the first
  completion clears `process.J` (the web app's `runningThreads` normally keeps it hidden).
* The platform guard was dropped for byte budget, so on win32/darwin this predicate would
  also let idle X quit. Linux target.
* The "job running → hide" branch is covered by the semantic tests, not by an automated
  end-to-end run (that needs a real Codex turn on your account).

## Layout

```
gptcloser.py            single-file CLI, stdlib only
tests/test_gptcloser.py 22 unittest cases on synthetic asar archives
tests/fragments.js      semantic checks read out of a real bundle (node)
```
