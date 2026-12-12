#!/usr/bin/env python3
"""gptcloser — make the ChatGPT/Codex desktop window's X button actually close the app.

The app (package `chatgpt`, Electron/"owl" runtime) hides the last window to the tray
instead of quitting whenever a tray icon exists. Its close handler asks:

    canHideLastWindowToTray()  ->  function eNw(){ return eNg && eNd?.isReady() === !0 }

which never considers whether work is in flight, and the same predicate gates
`window-all-closed`, so the process survives the window. gptcloser patches the bundle so
X quits when nothing is running and still hides to the tray while a Codex turn runs.

Hard constraint (learned the hard way): this runtime addresses app.asar by *baked
absolute offsets* — it pread()s package.json at a fixed byte offset instead of resolving
it through the header. Any change to the header length, to a file's offset/size, or an
appended byte that moves the pack shifts those reads and the app exits 1 with no output
at all. Every edit here is therefore length-neutral: added code is paid for by deleting
trailing source-map comments and blank lines inside the same file, and the header JSON
keeps its exact byte length (only fixed-width integrity digests change).

Edits and pins are data (`pins.json`), one profile per app build, so a new build is a
`reanchor` run away instead of a code change.

Subcommands: status, patch, revert, verify, backup, reanchor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

__version__ = "1.2.0"

DEFAULT_BUNDLE = Path("/usr/lib/chatgpt/resources/app.asar")
BACKUP_DIR = Path(os.environ.get("GPTCLOSER_BACKUP_DIR", "/var/backups/gptcloser"))
PINS = Path(__file__).resolve().with_name("pins.json")
BLOCK = 4 * 1024 * 1024

TAIL_COMMENTS = re.compile(r"(?:\n//#[^\n]*)+\n?\Z")
IDENT = r"[A-Za-z_$][A-Za-z0-9_$]*"

# Close-while-busy now minimises to the taskbar (a normal window state the WM can restore)
# instead of hiding the window in the tray. It costs one word in the profile's replace
# string, so a profile in pins.json can opt back into tray-hide by using `hide()` there.


class BundleError(RuntimeError):
    pass


class UnsupportedBundle(BundleError):
    """The bundle is not a version this patcher has a profile for."""


# --- asar primitives ---------------------------------------------------------
class Asar:
    """A parsed app.asar kept as raw bytes so edits can be applied in place."""

    def __init__(self, raw: bytes):
        if len(raw) < 16 or struct.unpack("<I", raw[0:4])[0] != 4:
            raise BundleError("not an asar archive (bad pickle header)")
        f1, f2, jl = struct.unpack("<III", raw[4:16])
        if f1 != jl + 11 or f2 != jl + 7:
            raise BundleError("unexpected asar header sizes")
        self.raw = bytes(raw)
        self.jl = jl
        self.header = json.loads(raw[16:16 + jl].decode())
        self.base = 16 + jl
        self.base += (-self.base) % 4
        self.entries = {}
        self._walk(self.header, "")

    def _walk(self, node, prefix):
        for name, value in node["files"].items():
            path = prefix + "/" + name
            if "files" in value:
                self._walk(value, path)
            else:
                self.entries[path] = value

    @classmethod
    def read(cls, path: Path) -> "Asar":
        return cls(Path(path).read_bytes())

    def span(self, path):
        meta = self.entries.get(path)
        if meta is None:
            raise BundleError(f"archive entry missing: {path}")
        if "offset" not in meta:
            raise BundleError(f"{path} is stored outside the archive (asar.unpacked)")
        off, size = int(meta["offset"]), int(meta["size"])
        return self.base + off, size

    def read_file(self, path) -> bytes:
        start, size = self.span(path)
        return self.raw[start:start + size]

    def data_end(self) -> int:
        return max(int(m["offset"]) + int(m["size"])
                   for m in self.entries.values() if "offset" in m)

    def layout(self):
        return {p: (m.get("offset"), m.get("size")) for p, m in self.entries.items()}

    def version(self):
        try:
            pkg = json.loads(self.read_file("/package.json"))
            return pkg.get("version"), pkg.get("description") or pkg.get("name")
        except Exception:
            return None, None

    def js_files(self):
        """Yield (path, text) for archive members that can hold main-process code."""
        for path, meta in self.entries.items():
            if not path.endswith((".js", ".cjs", ".mjs")) or "offset" not in meta:
                continue
            if int(meta["size"]) > 64 * 1024 * 1024:
                continue
            yield path, self.read_file(path).decode("utf-8", "replace")


def integrity(data: bytes, block: int = BLOCK) -> dict:
    blocks = [hashlib.sha256(data[i:i + block]).hexdigest()
              for i in range(0, len(data), block)]
    return {"algorithm": "SHA256",
            "hash": hashlib.sha256(data).hexdigest(),
            "blockSize": block,
            "blocks": blocks or [hashlib.sha256(b"").hexdigest()]}


# --- pins --------------------------------------------------------------------
def load_pins(path: Path = None) -> dict:
    path = path or PINS
    try:
        pins = json.loads(Path(path).read_text())
    except OSError as exc:
        raise BundleError(f"cannot read {path}: {exc}")
    except ValueError as exc:
        raise BundleError(f"{path} is not valid JSON: {exc}")
    if pins.get("schema") != 1 or not isinstance(pins.get("profiles"), dict):
        raise BundleError(f"{path}: unsupported schema")
    return pins


def version_key(version: str):
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.+-]", version or "")[:4])


def select_profile(asar: Asar, pins: dict, allow_unsupported: bool = False) -> tuple[str, dict]:
    version, _desc = asar.version()
    profiles = pins["profiles"]
    if version in profiles:
        return version, profiles[version]
    if not allow_unsupported:
        known = ", ".join(sorted(profiles, key=version_key)) or "none"
        raise UnsupportedBundle(
            f"no profile for chatgpt {version or '?'} (gptcloser {__version__} knows: {known}). "
            f"Run `gptcloser.py reanchor --asar <pristine app.asar> --write` to add one, or "
            f"--allow-unsupported-version to try the newest profile's anchors anyway")
    newest = max(profiles, key=version_key)
    print(f"warning: --allow-unsupported-version: using profile {newest} for "
          f"chatgpt {version}", file=sys.stderr)
    return version, profiles[newest]


def edits_by_file(profile: dict) -> dict[str, list[tuple[str, str]]]:
    grouped: dict[str, list[tuple[str, str]]] = {}
    for edit in profile["edits"]:
        grouped.setdefault(edit["file"], []).append((edit["find"], edit["replace"]))
    return grouped


def edit_state(asar: Asar, profile: dict) -> str:
    """pristine | patched | partial | unknown"""
    pristine = patched = 0
    for path, edits in edits_by_file(profile).items():
        try:
            text = asar.read_file(path).decode("utf-8", "replace")
        except BundleError:
            return "unknown"
        for old, new in edits:
            if new in text and old not in text:
                patched += 1
            elif old in text and new not in text:
                pristine += 1
    total = len(profile["edits"])
    if total and patched == total:
        return "patched"
    if total and pristine == total:
        return "pristine"
    return "partial" if patched or pristine else "unknown"


def check_supported(asar: Asar, profile: dict, version: str, *, bundle: Path | None = None,
                    expect: str | None = None, allow_unsupported: bool = False) -> list[str]:
    """Gate the run on the profile pin. `expect` pins exact bytes: 'pristine'/'patched'."""
    problems = []
    pinned_version, _desc = asar.version()
    if pinned_version != version:
        problems.append(f"app version {pinned_version or '?'} != profile {version}")
    if bundle is not None:
        runtime = runtime_version(Path(bundle))
        if runtime and profile.get("runtime_version") and runtime != profile["runtime_version"]:
            problems.append(f"runtime {runtime} != pinned {profile['runtime_version']}")
    for path, size in profile["targets"].items():
        meta = asar.entries.get(path)
        if meta is None or "size" not in meta:
            problems.append(f"archive entry missing: {path}")
        elif int(meta["size"]) != size:
            problems.append(f"{path}: {int(meta['size']):,} bytes, expected {size:,}")
    if expect:
        pinned = profile.get(f"{expect}_sha256")
        digest = hashlib.sha256(asar.raw).hexdigest()
        if pinned and digest != pinned:
            problems.append(f"bundle is not the pinned {expect} build (sha256 "
                            f"{digest[:16]}…, expected {pinned[:16]}…)")
    if problems:
        message = "; ".join(problems)
        if not allow_unsupported:
            raise UnsupportedBundle(
                f"unsupported bundle for gptcloser {__version__} "
                f"(profile chatgpt {version}): {message}")
        print(f"warning: --allow-unsupported-version overrides: {message}", file=sys.stderr)
    return problems


# --- length-neutral editing --------------------------------------------------
def reclaimable(text: str) -> tuple[int, int]:
    m = TAIL_COMMENTS.search(text)
    tail = len(m.group(0)) if m else 0
    dup = sum(1 for m2 in re.finditer(r"\n\n", text)
              if m2.start() and text[m2.start() - 1] in ";})]")
    return tail, dup


def make_length_neutral(text: str, budget: int) -> str:
    if budget < 0:
        raise BundleError("replacement is shorter than the original; refusing to guess")
    if budget == 0:
        return text
    tail, dup = reclaimable(text)
    if tail + dup < budget:
        raise BundleError(f"only {tail + dup} reclaimable bytes, need {budget} "
                          f"(this build has no room for the edit)")
    m = TAIL_COMMENTS.search(text)
    if m and tail:
        take = min(tail, budget)
        text = text[:len(text) - take]
        budget -= take
    while budget:
        hit = None
        for m2 in re.finditer(r"\n\n", text):
            if m2.start() and text[m2.start() - 1] in ";})]":
                hit = m2.start()
                break
        if hit is None:
            raise BundleError("ran out of reclaimable newlines")
        text = text[:hit] + text[hit + 1:]
        budget -= 1
    return text


def node_check(data: bytes) -> None:
    node = shutil.which("node")
    if not node:
        print("warning: node not found, syntax check skipped", file=sys.stderr)
        return
    err = ""
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in (".js", ".mjs"):
            candidate = Path(tmp) / ("chunk" + suffix)
            candidate.write_bytes(data)
            proc = subprocess.run([node, "--check", str(candidate)],
                                  capture_output=True, text=True)
            if proc.returncode == 0:
                return
            err = proc.stderr
    raise BundleError("patched file does not parse:\n" + err.strip()[:1200])


def build_patched(asar: Asar, profile: dict, *, quiet: bool = False) -> bytes:
    """Return a patched archive image: same size, same layout, new content."""
    out = bytearray(asar.raw)
    data_end = asar.data_end()
    if len(asar.raw) != asar.base + data_end:
        raise BundleError(
            f"archive has {len(asar.raw) - asar.base - data_end} trailing bytes past its "
            f"data section; refusing to patch an unexpected layout")

    for path, edits in edits_by_file(profile).items():
        start, size = asar.span(path)
        text = asar.read_file(path).decode("utf-8")
        grown = text
        for old, new in edits:
            found = grown.count(old)
            if found != 1:
                raise BundleError(f"{path}: anchor appears {found}x, expected 1 "
                                  f"({old[:60]!r})")
            grown = grown.replace(old, new, 1)
        added = len(grown.encode()) - size
        data = make_length_neutral(grown, added).encode()
        if len(data) != size:
            raise BundleError(f"{path}: length drifted {len(data)} != {size}")
        node_check(data)
        out[start:start + size] = data
        asar.entries[path]["integrity"] = integrity(data)
        if not quiet:
            print(f"  {path}  +{added:>3} bytes reclaimed, {size} bytes kept")

    header = json.dumps(asar.header, separators=(",", ":")).encode()
    if len(header) != asar.jl:
        raise BundleError(f"header grew {len(header) - asar.jl:+d} bytes; that shifts the "
                          f"runtime's baked offsets")
    out[16:16 + asar.jl] = header
    if len(out) != len(asar.raw):
        raise BundleError("archive size changed")
    return bytes(out)


# --- anchor discovery (reanchor) ---------------------------------------------
A_CANDIDATE = re.compile(r"function (" + IDENT + r")\(\)\{return " + IDENT +
                         r"&&" + IDENT + r"\?\.isReady\(\)===!0\}")
# the tray-hide action inside the window close handler:
#   ...canHideLastWindowToTray?.()===!0&&!t){e.preventDefault(),F.hide();return}
M_CANDIDATE = re.compile(r"canHideLastWindowToTray\?\.\(\)===!0&&!" + IDENT +
                         r"\)\{(" + IDENT + r")\.preventDefault\(\),(" + IDENT +
                         r")\.hide\(\);return\}")
B_CANDIDATE = re.compile(r"setTrayThreads:(" + IDENT + r")=>\{for\(let (" + IDENT + r") of\(")
C_CANDIDATE = re.compile(r"notifyInternalNotificationHandlers\((" + IDENT + r"),(" + IDENT +
                         r")\)\{for\(let\[")


def discover_edits(asar: Asar) -> tuple[list[dict], dict[str, int], list[str]]:
    """Find the three edit anchors structurally, so a renamed/relocated build still works."""
    notes = []
    edits: list[dict] = []
    targets: dict[str, int] = {}
    found_a = found_b = found_c = found_m = False
    patched_markers = ("&&(process.J||process.A)", "process.A=!!",
                       'process.J="turn/started"')

    markers_seen = set()
    for path, text in asar.js_files():
        markers_seen.update(m for m in patched_markers if m in text)
        if not (found_a and found_b and found_c):
            if not found_a and "canHideLastWindowToTray" in text:
                ident = re.search(r"canHideLastWindowToTray:\s*(" + IDENT + ")", text)
                pattern = (r"function " + re.escape(ident.group(1)) +
                           r"\(\)\{return [^}]*isReady\(\)===!0\}") if ident else None
                match = re.search(pattern, text) if pattern else None
                match = match or A_CANDIDATE.search(text)
                if match and text.count(match.group(0)) == 1:
                    old = match.group(0)
                    edits.append({"file": path, "find": old,
                                  "replace": old[:-1] + "&&(process.J||process.A)}"})
                    targets[path] = len(text.encode()) if path not in targets else targets[path]
                    found_a = True
                    notes.append(f"A: tray-hide predicate at {path}")
            if not found_b and "setTrayThreads" in text:
                match = B_CANDIDATE.search(text)
                if match and text.count(match.group(0)) == 1:
                    arg, var = match.group(1), match.group(2)
                    replacement = (f"setTrayThreads:{arg}=>{{try{{process.A=!!{arg}"
                                   f".trayMenuThreads?.runningThreads?.length}}catch{{}};"
                                   f"for(let {var} of(")
                    edits.append({"file": path, "find": match.group(0),
                                  "replace": replacement})
                    found_b = True
                    notes.append(f"B: setTrayThreads handler at {path}")
            if not found_m and "canHideLastWindowToTray" in text:
                match = M_CANDIDATE.search(text)
                if match:
                    ev, win = match.group(1), match.group(2)
                    find = f"{ev}.preventDefault(),{win}.hide();return}}"
                    replacement = f"{ev}.preventDefault(),{win}.minimize();return}}"
                    if text.count(find) == 1:
                        edits.append({"file": path, "find": find, "replace": replacement,
                                      "optional": True})
                        found_m = True
                        notes.append(f"M: close-to-taskbar (minimise) at {path}")
                    else:
                        notes.append("M: close action not unique, taskbar-close skipped")
            if not found_c and "notifyInternalNotificationHandlers" in text:
                match = C_CANDIDATE.search(text)
                if match and text.count(match.group(0)) == 1:
                    notif = match.group(1)
                    replacement = (f"notifyInternalNotificationHandlers({match.group(1)},"
                                   f"{match.group(2)})"
                                   f'{{try{{process.J="turn/started"==={notif}.method||'
                                   f'("turn/completed"!=={notif}.method&&process.J)}}'
                                   f"catch{{}};for(let[")
                    edits.append({"file": path, "find": match.group(0),
                                  "replace": replacement})
                    found_c = True
                    notes.append(f"C: turn notifications at {path}")

    missing = [name for name, ok in (("A", found_a), ("B", found_b), ("C", found_c)) if not ok]
    if not found_m:
        notes.append("M: minimise-to-taskbar edit unavailable in this build "
                     "(optional; patch continues with tray-hide)")
    if missing:
        hint = ("; this bundle is already patched — revert it first, or point --asar at a "
                "pristine archive" if markers_seen else
                "; this build needs a code look, not just a re-anchor")
        raise BundleError(f"anchors not found for edits {', '.join(missing)}{hint}")
    # sizes come from the archive, not from the decoded text
    targets = {edit["file"]: int(asar.entries[edit["file"]]["size"]) for edit in edits}
    return edits, targets, notes


def build_profile(asar: Asar, version: str, runtime: str | None, notes: list[str]) -> dict:
    edits, targets, found = discover_edits(asar)
    notes.extend(found)
    profile = {
        "runtime_version": runtime or "",
        "pristine_sha256": hashlib.sha256(asar.raw).hexdigest(),
        "patched_sha256": "",
        "targets": targets,
        "edits": edits,
    }
    patched = build_patched(Asar(asar.raw), profile, quiet=True)
    profile["patched_sha256"] = hashlib.sha256(patched).hexdigest()
    after = Asar(patched)
    if edit_state(after, profile) != "patched":
        raise BundleError("re-anchored build did not verify as patched")
    for note in notes:
        print(f"  {note}")
    return profile


# --- environment helpers -----------------------------------------------------
def app_running() -> list[int]:
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() == "ChatGPT":
                pids.append(int(entry.name))
        except OSError:
            continue
    return pids


def package_version(bundle: Path) -> str | None:
    for name in ("linux-package-metadata.json", "owl-electron-app.json"):
        try:
            data = json.loads((bundle.parent / name).read_text())
        except (OSError, ValueError):
            continue
        if data.get("version"):
            return str(data["version"])
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "chatgpt"],
                             capture_output=True, text=True, check=True)
        return out.stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None


def runtime_version(bundle: Path) -> str | None:
    for candidate in (bundle.parent / "version", bundle.parent.parent / "version"):
        try:
            text = candidate.read_text().strip()
        except OSError:
            continue
        if text:
            return text
    return None


def ensure_dir(path: Path) -> None:
    if path.is_dir():
        return
    if os.geteuid() == 0 or os.access(path.parent, os.W_OK):
        path.mkdir(parents=True, exist_ok=True)
    else:
        subprocess.run(["sudo", "mkdir", "-p", str(path)], check=True)


def backup_path_for(bundle: Path) -> Path:
    try:
        digest = hashlib.sha256(bundle.read_bytes()).hexdigest()[:12]
    except OSError:
        digest = "unknown"
    return BACKUP_DIR / f"{bundle.name}.{digest}.orig"


def find_backup(bundle: Path, explicit: Path | None, profile: dict | None) -> Path | None:
    if explicit:
        return explicit if explicit.exists() else None
    for candidate in sorted(BACKUP_DIR.glob(f"{bundle.name}.*.orig"), reverse=True):
        try:
            asar = Asar.read(candidate)
            if profile and edit_state(asar, profile) != "pristine":
                continue
            return candidate
        except (BundleError, OSError):
            continue
    return None


def install_file(src: Path, dst: Path, root_owned: bool) -> None:
    needs_root = root_owned or not os.access(dst.parent, os.W_OK)
    staged = dst.parent / f".{dst.name}.gptcloser-new"
    if needs_root and os.geteuid() != 0:
        subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                        str(src), str(staged)], check=True)
        subprocess.run(["sudo", "mv", "-f", str(staged), str(dst)], check=True)
    else:
        shutil.copyfile(src, staged)
        os.chmod(staged, 0o644)
        os.replace(staged, dst)


def save_backup(bundle: Path, dest: Path) -> Path:
    ensure_dir(dest.parent)
    if os.geteuid() == 0 or os.access(dest.parent, os.W_OK):
        shutil.copyfile(bundle, dest)
        os.chmod(dest, 0o644)
    else:
        subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                        str(bundle), str(dest)], check=True)
    return dest


def write_pins(pins: dict, path: Path) -> None:
    ordered = {v: pins["profiles"][v] for v in sorted(pins["profiles"], key=version_key)}
    payload = {"schema": 1, "profiles": ordered}
    Path(path).write_text(json.dumps(payload, indent=2) + "\n")


# --- subcommands -------------------------------------------------------------
def cmd_status(args) -> int:
    bundle = Path(args.asar)
    if not bundle.exists():
        print(f"bundle not found: {bundle}", file=sys.stderr)
        return 2
    asar = Asar.read(bundle)
    pins = load_pins()
    version, desc = asar.version()
    sha = hashlib.sha256(asar.raw).hexdigest()
    print(f"bundle   {bundle}")
    print(f"package  chatgpt {package_version(bundle) or '?'}")
    print(f"app      {desc or '?'} {version or '?'}")
    print(f"runtime  {runtime_version(bundle) or '?'}")
    print(f"size     {len(asar.raw):,} bytes  sha256 {sha[:16]}…")
    try:
        pinned_version, profile = select_profile(asar, pins, args.allow_unsupported_version)
    except UnsupportedBundle as exc:
        print("state    ?")
        print(f"support  MISMATCH — {exc}")
        return 0
    state = edit_state(asar, profile)
    print(f"state    {state}")
    for path, size in profile["targets"].items():
        print(f"target   {path}  {size:,} B")
    print(f"running  {'yes, pids ' + ' '.join(map(str, app_running())) if app_running() else 'no'}")
    backup = find_backup(bundle, Path(args.backup) if args.backup else None, profile)
    print(f"backup   {backup if backup else 'none managed'}")
    try:
        check_supported(asar, profile, pinned_version, bundle=bundle,
                        expect="pristine" if state == "pristine" else None)
        print(f"support  pinned build ok (profile {pinned_version})")
    except UnsupportedBundle as exc:
        print(f"support  MISMATCH — {exc}")
    return 0


def cmd_patch(args) -> int:
    bundle = Path(args.asar)
    asar = Asar.read(bundle)
    pins = load_pins()
    version, profile = select_profile(asar, pins, args.allow_unsupported_version)
    state = edit_state(asar, profile)
    check_supported(asar, profile, version, bundle=bundle,
                    expect="pristine" if state == "pristine" else None,
                    allow_unsupported=args.allow_unsupported_version)
    if state == "patched" and not args.force:
        print(f"already patched: {bundle}")
        return 0
    if state not in ("pristine", "patched"):
        print(f"bundle is in state '{state}'; refusing (use --force to override)",
              file=sys.stderr)
        return 3
    installing = not (args.out or args.dry_run)
    pids = app_running()
    if installing and pids and not args.force:
        print(f"refusing: the app is running (pids {' '.join(map(str, pids))}); "
              f"quit it first or pass --force", file=sys.stderr)
        return 4

    print(f"patching {bundle}  (profile chatgpt {version})")
    patched = build_patched(asar, profile)

    check = Asar(patched)
    if len(patched) != len(asar.raw):
        raise BundleError("size drift")
    if check.layout() != asar.layout():
        raise BundleError("layout drift")
    if edit_state(check, profile) != "patched":
        raise BundleError("post-patch state is not 'patched'")
    digest = hashlib.sha256(patched).hexdigest()
    if profile.get("patched_sha256") and digest != profile["patched_sha256"]:
        message = (f"patched archive sha256 {digest[:16]}… does not match the profile "
                   f"{profile['patched_sha256'][:16]}… — pins and code disagree; "
                   f"re-run reanchor")
        if not args.allow_unsupported_version:
            raise BundleError(message)
        print(f"warning: {message}", file=sys.stderr)

    if args.out:
        out = Path(args.out)
    else:
        fd, tmpname = tempfile.mkstemp(suffix=".asar")
        os.close(fd)
        out = Path(tmpname)
    out.write_bytes(patched)
    print(f"  verified: {len(patched):,} bytes, layout unchanged, sha256 {digest[:16]}…")

    if args.dry_run or args.out:
        print(f"  wrote {out}")
        return 0
    if state == "pristine":
        dest = save_backup(bundle, Path(args.backup) if args.backup else backup_path_for(bundle))
        print(f"  backup {dest}")
    install_file(out, bundle, root_owned=bundle.stat().st_uid == 0)
    print("installed")
    return 0


def cmd_revert(args) -> int:
    bundle = Path(args.asar)
    pins = load_pins()
    asar = Asar.read(bundle)
    version, profile = select_profile(asar, pins, args.allow_unsupported_version)
    src = find_backup(bundle, Path(args.backup) if args.backup else None, profile)
    if not src:
        print(f"no managed backup in {BACKUP_DIR}; pass --backup PATH with a pristine "
              f"app.asar (or reinstall the package)", file=sys.stderr)
        return 2
    backup = Asar.read(src)
    if edit_state(backup, profile) != "pristine":
        print(f"{src} is not a pristine bundle for profile {version}; refusing",
              file=sys.stderr)
        return 3
    check_supported(backup, profile, version, expect="pristine",
                    allow_unsupported=args.allow_unsupported_version)
    pids = app_running()
    if pids and not args.force and not args.dry_run:
        print(f"refusing: the app is running (pids {' '.join(map(str, pids))})",
              file=sys.stderr)
        return 4
    if args.dry_run:
        print(f"would restore {src} -> {bundle}")
        return 0
    install_file(src, bundle, root_owned=bundle.stat().st_uid == 0)
    print(f"restored {src} -> {bundle}")
    return 0


def cmd_verify(args) -> int:
    bundle = Path(args.asar)
    asar = Asar.read(bundle)
    pins = load_pins()
    problems = []
    try:
        version, profile = select_profile(asar, pins, args.allow_unsupported_version)
    except UnsupportedBundle as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        print("1 problem(s)")
        return 1
    state = edit_state(asar, profile)
    try:
        check_supported(asar, profile, version, bundle=bundle,
                        expect="patched" if state == "patched" else None,
                        allow_unsupported=args.allow_unsupported_version)
    except UnsupportedBundle as exc:
        problems.append(str(exc))
    for path, meta in asar.entries.items():
        if "offset" not in meta:
            continue
        start, size = int(meta["offset"]), int(meta["size"])
        if start < 0 or size < 0 or start + size > asar.data_end():
            problems.append(f"{path}: range {start}..{start + size} outside the data section")
    if asar.base + asar.data_end() != len(asar.raw):
        problems.append("data section does not end at EOF (trailing or missing bytes)")
    if state != "patched":
        problems.append(f"state is '{state}', expected 'patched'")
    for path in profile["targets"]:
        data = asar.read_file(path)
        node_check(data)
        meta = asar.entries[path]
        if meta.get("integrity", {}).get("hash") != integrity(data)["hash"]:
            problems.append(f"{path}: integrity digest does not match content")
    if not problems and args.deep:
        node = shutil.which("node")
        runner = Path(__file__).parent / "tests" / "fragments.js"
        if node and runner.exists():
            proc = subprocess.run([node, str(runner), str(bundle)],
                                  capture_output=True, text=True)
            print(proc.stdout.rstrip())
            if proc.returncode != 0:
                problems.append("semantic fragment tests failed")
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    print("ok" if not problems else f"{len(problems)} problem(s)")
    return 0 if not problems else 1


def cmd_backup(args) -> int:
    """Register an existing pristine bundle as the managed restore point."""
    bundle = Path(args.asar)
    src = Path(args.from_) if args.from_ else bundle
    pins = load_pins()
    asar = Asar.read(src)
    version, profile = select_profile(asar, pins, args.allow_unsupported_version)
    if edit_state(asar, profile) != "pristine":
        print(f"{src} is not pristine for profile {version}; not registering it",
              file=sys.stderr)
        return 3
    if src != bundle:
        print(f"note: {src} is not the managed bundle {bundle}; recording it anyway")
    dest = Path(args.backup) if args.backup else backup_path_for(src)
    if dest.exists() and not args.force:
        print(f"backup already exists: {dest}")
        return 0
    ensure_dir(dest.parent)
    if os.geteuid() == 0 or os.access(dest.parent, os.W_OK):
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o644)
    else:
        subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                        str(src), str(dest)], check=True)
    print(f"registered {dest} ({dest.stat().st_size:,} bytes)")
    return 0


def cmd_reanchor(args) -> int:
    """Derive anchors for a new build and (optionally) add its profile to pins.json."""
    bundle = Path(args.asar)
    asar = Asar.read(bundle)
    version, desc = asar.version()
    if not version:
        print("cannot read /package.json from the bundle", file=sys.stderr)
        return 2
    pins = load_pins()
    if version in pins["profiles"] and not args.force:
        print(f"chatgpt {version} is already pinned; use --force to regenerate")
        return 0

    runtime = args.runtime or runtime_version(bundle) or (
        pins["profiles"][max(pins["profiles"], key=version_key)].get("runtime_version")
        if pins["profiles"] else "")
    print(f"re-anchoring chatgpt {version} ({desc})  runtime {runtime or '?'}")
    profile = build_profile(asar, version, runtime, [])
    print(f"  pristine sha256 {profile['pristine_sha256'][:16]}…")
    print(f"  patched  sha256 {profile['patched_sha256'][:16]}…")

    pins["profiles"][version] = profile
    if args.write:
        write_pins(pins, Path(args.pins) if args.pins else PINS)
        print(f"  wrote {Path(args.pins) if args.pins else PINS}")
    else:
        print(json.dumps({version: profile}, indent=2))
        print("  (dry run; pass --write to record it)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--asar", default=str(DEFAULT_BUNDLE),
                        help=f"bundle to operate on (default {DEFAULT_BUNDLE})")
    common.add_argument("--backup", help="explicit backup path")
    common.add_argument("--force", action="store_true", help="ignore safety refusals")
    common.add_argument("--allow-unsupported-version", action="store_true",
                        help="use the newest profile for an unknown build (anchors and "
                             "byte budget are still enforced)")

    parser = argparse.ArgumentParser(
        prog="gptcloser",
        description="Make the ChatGPT/Codex desktop X button quit unless a job is running.")
    parser.add_argument("--version", action="version",
                        version=f"gptcloser {__version__} (pins: {PINS})")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("status", parents=[common], help="show bundle state (default)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("patch", parents=[common], help="apply the X-close patch")
    p.add_argument("--dry-run", action="store_true", help="build and verify, install nothing")
    p.add_argument("--out", help="write the patched archive here instead of installing")
    p.set_defaults(func=cmd_patch)

    p = sub.add_parser("revert", parents=[common], help="restore the managed backup")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_revert)

    p = sub.add_parser("verify", parents=[common], help="re-check an installed bundle")
    p.add_argument("--deep", action="store_true", help="also run the semantic tests")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("backup", parents=[common],
                       help="register a pristine archive as the restore point")
    p.add_argument("--from", dest="from_", help="pristine app.asar to copy")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("reanchor", parents=[common],
                       help="derive anchors for a new build and add its profile")
    p.add_argument("--write", action="store_true", help="record the profile in pins.json")
    p.add_argument("--pins", help="pins.json to update (default: alongside this script)")
    p.add_argument("--runtime", help="runtime version to pin (default: read from the package)")
    p.set_defaults(func=cmd_reanchor)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args([*(argv or []), "status"])
    try:
        return args.func(args)
    except BundleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"error: command failed: {exc.cmd}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:      # e.g. `gptcloser status | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
