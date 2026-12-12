#!/usr/bin/env python3
"""gptcloser — make the ChatGPT/Codex desktop window's X button actually close the app.

The app (package `chatgpt`, Electron/"owl" runtime) hides the last window to the tray
instead of quitting, whenever a tray icon exists. Its close handler asks:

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

Subcommands: status, patch, revert, verify, backup.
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

__version__ = "1.1.0"

DEFAULT_BUNDLE = Path("/usr/lib/chatgpt/resources/app.asar")
BACKUP_DIR = Path(os.environ.get("GPTCLOSER_BACKUP_DIR", "/var/backups/gptcloser"))
BLOCK = 4 * 1024 * 1024

CHUNK = "/.vite/build/early-bootstrap-916-0458cb84703c8c0c.js"
HOST = "/.vite/build/app-server-host.js"

# --- the three edits ---------------------------------------------------------
# A) the tray-hide predicate also needs a running turn
A_OLD = "function eNw(){return eNg&&eNd?.isReady()===!0}"
A_NEW = "function eNw(){return eNg&&eNd?.isReady()===!0&&(process.J||process.A)}"

# B) the web app's tray payload carries runningThreads -> process.A
B_OLD = "setTrayThreads:e=>{for(let t of(P=e.trayMenuThreads,"
B_NEW = ("setTrayThreads:e=>{try{process.A=!!e.trayMenuThreads?.runningThreads?.length}"
         "catch{};for(let t of(P=e.trayMenuThreads,")

# C) app-server turn notifications -> process.J (authoritative)
C_OLD = "notifyInternalNotificationHandlers(e,t){for(let[r,n]of(this.executorRequests."
C_NEW = ('notifyInternalNotificationHandlers(e,t){try{process.J="turn/started"===e.method'
         '||("turn/completed"!==e.method&&process.J)}'
         "catch{};for(let[r,n]of(this.executorRequests.")

EDITS = {
    CHUNK: [(A_OLD, A_NEW), (B_OLD, B_NEW)],
    HOST: [(C_OLD, C_NEW)],
}

# --- version pin -------------------------------------------------------------
# The anchors above are exact minified strings from one specific build. On any other
# build they either vanish (anchor error) or survive while the surrounding semantics
# changed (silent breakage). So this patcher is pinned: same app version, same runtime,
# same target file sizes, same pristine bytes. Override deliberately with
# --allow-unsupported-version, which still enforces the anchors and the byte budget.
PROFILE = {
    "package_version": "26.1209.21633",
    "runtime_version": "159.0.8154.59",
    "pristine_sha256": "2f513b0d51c3e036e17a65f789f0fa2e684846bace0ffe52943f76e3af618fb3",
    "patched_sha256": "9afb155589a93dc4a146bdcefb7f54a47f2482acd6d028142afe0d41f5a5ea43",
    "targets": {CHUNK: 4733144, HOST: 2039881},
}

TAIL_COMMENTS = re.compile(r"(?:\n//#[^\n]*)+\n?\Z")


class BundleError(RuntimeError):
    pass


class UnsupportedBundle(BundleError):
    """The bundle is not the version this patcher was written for."""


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

    # -- data section ---------------------------------------------------------
    def span(self, path):
        meta = self.entries[path]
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
        """offset/size snapshot, used to prove a patch did not move anything."""
        return {p: (m.get("offset"), m.get("size")) for p, m in self.entries.items()}

    def version(self):
        try:
            pkg = json.loads(self.read_file("/package.json"))
            return pkg.get("version"), pkg.get("description") or pkg.get("name")
        except Exception:
            return None, None


def integrity(data: bytes, block: int = BLOCK) -> dict:
    blocks = [hashlib.sha256(data[i:i + block]).hexdigest()
              for i in range(0, len(data), block)]
    return {"algorithm": "SHA256",
            "hash": hashlib.sha256(data).hexdigest(),
            "blockSize": block,
            "blocks": blocks or [hashlib.sha256(b"").hexdigest()]}


# --- state -------------------------------------------------------------------
def check_supported(asar: Asar, *, bundle: Path | None = None, expect: str | None = None,
                    allow_unsupported: bool = False) -> list[str]:
    """Gate the run on the pinned profile. `expect` pins the exact bytes: 'pristine'
    before patching, 'patched' when verifying an installation."""
    problems = []
    version, _desc = asar.version()
    if version != PROFILE["package_version"]:
        problems.append(f"app version {version or '?'} is not the supported "
                        f"{PROFILE['package_version']}")
    if bundle is not None:
        runtime = runtime_version(Path(bundle))
        if runtime and runtime != PROFILE["runtime_version"]:
            problems.append(f"runtime {runtime} is not the supported "
                            f"{PROFILE['runtime_version']}")
    for path, size in PROFILE["targets"].items():
        meta = asar.entries.get(path)
        if meta is None or "size" not in meta:
            problems.append(f"archive entry missing: {path}")
        elif int(meta["size"]) != size:
            problems.append(f"{path}: {int(meta['size']):,} bytes, expected {size:,}")
    if expect:
        pinned = PROFILE[f"{expect}_sha256"]
        digest = hashlib.sha256(asar.raw).hexdigest()
        if digest != pinned:
            problems.append(f"bundle is not the pinned {expect} build "
                            f"(sha256 {digest[:16]}…, expected {pinned[:16]}…)")
    if problems:
        message = "; ".join(problems)
        if not allow_unsupported:
            raise UnsupportedBundle(f"unsupported bundle for gptcloser {__version__} "
                                    f"(ascribed chatgpt {PROFILE['package_version']}/"
                                    f"runtime {PROFILE['runtime_version']}): {message}")
        print(f"warning: --allow-unsupported-version overrides: {message}", file=sys.stderr)
    return problems


def edit_state(asar: Asar) -> str:
    """pristine | patched | partial | unknown"""
    pristine = patched = 0
    for path, edits in EDITS.items():
        text = asar.read_file(path).decode("utf-8", "replace")
        for old, new in edits:
            if new in text and old not in text:
                patched += 1
            elif old in text and new not in text:
                pristine += 1
    total = sum(len(v) for v in EDITS.values())
    if patched == total:
        return "patched"
    if pristine == total:
        return "pristine"
    return "partial" if patched or pristine else "unknown"


def reclaimable(text: str) -> tuple[int, int]:
    """Bytes we may delete without changing behaviour: trailing //# comments, blank lines."""
    m = TAIL_COMMENTS.search(text)
    tail = len(m.group(0)) if m else 0
    dup = sum(1 for j in re.finditer(r"\n\n", text) if j.start() and text[j.start() - 1] in ";})]")
    return tail, dup


def make_length_neutral(text: str, budget: int) -> str:
    if budget < 0:
        raise BundleError("replacement is shorter than the original; refusing to guess")
    if budget == 0:
        return text
    tail, dup = reclaimable(text)
    if tail + dup < budget:
        raise BundleError(f"only {tail + dup} reclaimable bytes, need {budget} "
                          f"(bundle layout changed; review the anchors)")
    m = TAIL_COMMENTS.search(text)
    if m and tail:
        take = min(tail, budget)
        text = text[:len(text) - take]
        budget -= take
    while budget:
        hit = None
        for j in re.finditer(r"\n\n", text):
            if j.start() and text[j.start() - 1] in ";})]":
                hit = j.start()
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
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in (".js", ".mjs"):
            candidate = Path(tmp) / ("chunk" + suffix)
            candidate.write_bytes(data)
            proc = subprocess.run([node, "--check", str(candidate)],
                                  capture_output=True, text=True)
            if proc.returncode == 0:
                return
            last = proc.stderr
    raise BundleError("patched file does not parse:\n" + last.strip()[:1200])


def build_patched(asar: Asar) -> bytes:
    """Return a full patched archive image: same size, same layout, new content."""
    out = bytearray(asar.raw)
    data_end = asar.data_end()
    if len(asar.raw) != asar.base + data_end:
        raise BundleError(
            f"archive has {len(asar.raw) - asar.base - data_end} trailing bytes past its "
            f"data section; refusing to patch an unexpected layout")

    for path, edits in EDITS.items():
        start, size = asar.span(path)
        text = asar.read_file(path).decode("utf-8")
        grown = text
        for old, new in edits:
            found = grown.count(old)
            if found != 1:
                raise BundleError(f"{path}: anchor appears {found}x, expected 1 "
                                  f"({old[:48]!r})")
            grown = grown.replace(old, new, 1)
        added = len(grown.encode()) - size
        neutral = make_length_neutral(grown, added)
        data = neutral.encode()
        if len(data) != size:
            raise BundleError(f"{path}: length drifted {len(data)} != {size}")
        node_check(data)
        out[start:start + size] = data
        asar.entries[path]["integrity"] = integrity(data)
        print(f"  {path}  +{added:>3} bytes reclaimed, {size} bytes kept")

    header = json.dumps(asar.header, separators=(",", ":")).encode()
    if len(header) != asar.jl:
        raise BundleError(f"header grew {len(header) - asar.jl:+d} bytes; that shifts the "
                          f"runtime's baked offsets")
    out[16:16 + asar.jl] = header
    if len(out) != len(asar.raw):
        raise BundleError("archive size changed")
    return bytes(out)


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
    """Installed package version (linux-package-metadata.json, else dpkg)."""
    for name in ("linux-package-metadata.json", "owl-electron-app.json"):
        try:
            data = json.loads((bundle.parent / name).read_text())
        except (OSError, ValueError):
            continue
        if data.get("version"):
            return str(data["version"])
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f=${Version}",
                              "chatgpt"], capture_output=True, text=True, check=True)
        return out.stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None


def runtime_version(bundle: Path) -> str | None:
    """Chromium/"owl" runtime build (the file literally called `version`)."""
    for candidate in (bundle.parent / "version", bundle.parent.parent / "version"):
        try:
            text = candidate.read_text().strip()
        except OSError:
            continue
        if text:
            return text
    return None


def backup_path_for(bundle: Path, content: Path | None = None) -> Path:
    """Name the restore point after the *pristine* content it holds."""
    try:
        digest = hashlib.sha256((content or bundle).read_bytes()).hexdigest()[:12]
    except OSError:
        digest = "unknown"
    return BACKUP_DIR / f"{bundle.name}.{digest}.orig"


def find_backup(bundle: Path, explicit: Path | None) -> Path | None:
    if explicit:
        return explicit if explicit.exists() else None
    for candidate in sorted(BACKUP_DIR.glob(f"{bundle.name}.*.orig"), reverse=True):
        try:
            if edit_state(Asar.read(candidate)) == "pristine":
                return candidate
        except (BundleError, OSError):
            continue
    return None


def install_file(src: Path, dst: Path, root_owned: bool) -> None:
    """Atomically replace dst with src, using sudo when dst is not writable."""
    needs_root = root_owned or not os.access(dst.parent, os.W_OK)
    staged = dst.parent / f".{dst.name}.gptcloser-new"
    if needs_root:
        if os.geteuid() != 0:
            subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                            str(src), str(staged)], check=True)
            subprocess.run(["sudo", "mv", "-f", str(staged), str(dst)], check=True)
        else:
            shutil.copyfile(src, staged)
            os.chmod(staged, 0o644)
            os.replace(staged, dst)
    else:
        shutil.copyfile(src, staged)
        os.chmod(staged, 0o644)
        os.replace(staged, dst)


def ensure_dir(path: Path) -> None:
    if path.is_dir():
        return
    if os.geteuid() == 0 or os.access(path.parent, os.W_OK):
        path.mkdir(parents=True, exist_ok=True)
    else:
        subprocess.run(["sudo", "mkdir", "-p", str(path)], check=True)


def save_backup(bundle: Path, dest: Path) -> Path:
    ensure_dir(dest.parent)
    if os.geteuid() == 0 or os.access(dest.parent, os.W_OK):
        shutil.copyfile(bundle, dest)
        os.chmod(dest, 0o644)
    else:
        subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                        str(bundle), str(dest)], check=True)
    return dest


# --- subcommands -------------------------------------------------------------
def cmd_status(args) -> int:
    bundle = Path(args.asar)
    if not bundle.exists():
        print(f"bundle not found: {bundle}", file=sys.stderr)
        return 2
    asar = Asar.read(bundle)
    ver, desc = asar.version()
    sha = hashlib.sha256(asar.raw).hexdigest()
    state = edit_state(asar)
    backup = find_backup(bundle, Path(args.backup) if args.backup else None)
    print(f"bundle   {bundle}")
    print(f"package  chatgpt {package_version(bundle) or '?'}")
    print(f"app      {desc or '?'} {ver or '?'}")
    print(f"runtime  {runtime_version(bundle) or '?'}")
    print(f"size     {len(asar.raw):,} bytes  sha256 {sha[:16]}…")
    print(f"state    {state}")
    for path in EDITS:
        print(f"target   {path}  {int(asar.entries[path]['size']):,} B")
    print(f"running  {'yes, pids ' + ' '.join(map(str, app_running())) if app_running() else 'no'}")
    print(f"backup   {backup if backup else 'none managed'}")
    try:
        check_supported(asar, bundle=bundle,
                        expect="pristine" if state == "pristine" else None)
        print(f"support  pinned build ok (ascribed {PROFILE['package_version']})")
    except UnsupportedBundle as exc:
        print(f"support  MISMATCH — {exc}")
    return 0


def cmd_patch(args) -> int:
    bundle = Path(args.asar)
    asar = Asar.read(bundle)
    state = edit_state(asar)
    # version pin first: a different build gets a clear refusal, not an anchor mystery
    check_supported(asar, bundle=bundle,
                    expect="pristine" if state == "pristine" else None,
                    allow_unsupported=args.allow_unsupported_version)
    if state == "patched" and not args.force:
        print(f"already patched: {bundle}")
        return 0
    if state not in ("pristine", "patched"):
        print(f"bundle is in state '{state}'; refusing (use --force to override)",
              file=sys.stderr)
        return 3
    pids = app_running()
    if pids and not args.force:
        print(f"refusing: the app is running (pids {' '.join(map(str, pids))}); "
              f"quit it first or pass --force", file=sys.stderr)
        return 4

    print(f"patching {bundle}")
    patched = build_patched(asar)

    # prove the result before touching the live file
    check = Asar(patched)
    if len(patched) != len(asar.raw):
        raise BundleError("size drift")
    private_layout = asar.layout()
    if check.layout() != private_layout:
        raise BundleError("layout drift")
    if edit_state(check) != "patched":
        raise BundleError("post-patch state is not 'patched'")

    if args.out:
        out = Path(args.out)
    else:
        fd, tmpname = tempfile.mkstemp(suffix=".asar")
        os.close(fd)
        out = Path(tmpname)
    out.write_bytes(patched)
    print(f"  verified: {len(patched):,} bytes, layout unchanged, state patched")

    if args.dry_run or args.out:
        print(f"  wrote {out}")
        return 0
    if state == "pristine":
        dest = save_backup(bundle, Path(args.backup) if args.backup else backup_path_for(bundle))
        print(f"  backup {dest}")
    install_file(out, bundle, root_owned=bundle.stat().st_uid == 0)
    sys.stderr.write("  " + subprocess.run(
        ["sha256sum", str(bundle)], capture_output=True, text=True).stdout)
    print("installed")
    return 0


def cmd_revert(args) -> int:
    bundle = Path(args.asar)
    src = find_backup(bundle, Path(args.backup) if args.backup else None)
    if not src:
        print(f"no managed backup in {BACKUP_DIR}; pass --backup PATH with a pristine "
              f"app.asar (or reinstall the package)", file=sys.stderr)
        return 2
    asar = Asar.read(src)
    if edit_state(asar) != "pristine":
        print(f"{src} is not a pristine bundle; refusing", file=sys.stderr)
        return 3
    check_supported(asar, expect="pristine",
                    allow_unsupported=args.allow_unsupported_version)
    pids = app_running()
    if pids and not args.force:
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
    problems = []
    state = edit_state(asar)
    try:
        check_supported(asar, bundle=bundle, expect="patched" if state == "patched" else None,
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
    for path in EDITS:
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
    asar = Asar.read(src)
    if edit_state(asar) != "pristine":
        print(f"{src} is not pristine; not registering it", file=sys.stderr)
        return 3
    if src != bundle:
        print(f"note: {src} is not the managed bundle {bundle}; "
              f"recording it as the restore point anyway")
    dest = Path(args.backup) if args.backup else backup_path_for(bundle, src)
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


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--asar", default=str(DEFAULT_BUNDLE),
                        help=f"bundle to operate on (default {DEFAULT_BUNDLE})")
    common.add_argument("--backup", help="explicit backup path")
    common.add_argument("--force", action="store_true", help="ignore safety refusals")
    common.add_argument("--allow-unsupported-version", action="store_true",
                        help="patch a build other than the pinned one (anchors and byte "
                             "budget are still enforced)")

    parser = argparse.ArgumentParser(
        prog="gptcloser",
        description="Make the ChatGPT/Codex desktop X button quit unless a job is running.")
    parser.add_argument("--version", action="version",
                        version=f"gptcloser {__version__} "
                                f"(pinned chatgpt {PROFILE['package_version']})")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("status", parents=[common], help="show bundle state (default)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("patch", parents=[common], help="apply the X-close patch")
    p.add_argument("--dry-run", action="store_true", help="build and verify, do not install")
    p.add_argument("--out", help="write the patched archive here instead of installing")
    p.set_defaults(func=cmd_patch)

    p = sub.add_parser("revert", parents=[common], help="restore the managed backup")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_revert)

    p = sub.add_parser("verify", parents=[common],
                       help="re-check an installed patched bundle")
    p.add_argument("--deep", action="store_true", help="also run the semantic tests")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("backup", parents=[common],
                       help="register a pristine archive as the restore point")
    p.add_argument("--from", dest="from_", help="pristine app.asar to copy")
    p.set_defaults(func=cmd_backup)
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
    sys.exit(main())
