#!/usr/bin/env python3
"""Offline tests for gptcloser: they build throw-away asar archives and pin files, and
never touch an installed bundle.

    python3 tests/test_gptcloser.py        (or: make test)
"""

import contextlib
import hashlib
import io
import json
import re
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import gptcloser as g  # noqa: E402


def filler(count=120):
    return "".join(f"var f{i}=1;\n\n" for i in range(count))


def chunk_js(names=None) -> bytes:
    """Main-bundle stand-in carrying the A, B and M anchors."""
    pred, arg, var, opt = names or ("eNw", "e", "t", "eNg")
    return (
        "var P=null,eNg=true,eNd={isReady:()=>true};\n"
        f"function {pred}(){{return eNg&&eNd?.isReady()===!0}}\n"
        f"var opt={{canHideLastWindowToTray:{pred}}};\n"
        f"var z={{setTrayThreads:{arg}=>{{for(let {var} of([])){{}}}}}};\n"
        'function wire(W){W.on("close",Ev=>{let t=!1;'
        "if(!t&&opt.canHideLastWindowToTray?.()===!0&&!t)"
        "{Ev.preventDefault(),W.hide();return}return})}\n"
        + filler()
        + "//# sourceMappingURL=chunk.js.map"
    ).encode()


def host_js(names=None) -> bytes:
    """Host-bundle stand-in carrying the C anchor."""
    n1, n2 = names or ("e", "t")
    return (
        f"class H{{notifyInternalNotificationHandlers({n1},{n2})"
        f"{{for(let[r,n]of(this.executorRequests.h)){{r(n)}}}}}}\n"
        + filler()
        + "//# sourceMappingURL=host.js.map\n"
        + "//# debugId=00000000-0000-0000-0000-000000000000\n"
    ).encode()


def integrity(data: bytes, block: int = g.BLOCK) -> dict:
    blocks = [hashlib.sha256(data[i:i + block]).hexdigest()
              for i in range(0, len(data), block)]
    return {"algorithm": "SHA256", "hash": hashlib.sha256(data).hexdigest(),
            "blockSize": block, "blocks": blocks}


def build_asar(files: dict[str, bytes]) -> bytes:
    tree = {"files": {}}
    layout = []
    offset = 0
    for path, data in files.items():
        layout.append((path, data, offset, len(data)))
        offset += len(data)
    by_path = {p: (d, o, s) for p, d, o, s in layout}
    for path, data, off, size in layout:
        node = tree
        parts = [p for p in path.split("/") if p]
        for part in parts[:-1]:
            node = node["files"].setdefault(part, {"files": {}})
        node["files"][parts[-1]] = {"size": size, "offset": str(off),
                                    "integrity": integrity(data)}
    del by_path
    header = json.dumps(tree, separators=(",", ":")).encode()
    jl = len(header)
    head = struct.pack("<IIII", 4, jl + 11, jl + 7, jl) + header
    head += b"\x00" * ((-len(head)) % 4)
    return head + b"".join(d for _p, d, _o, _s in layout)


class Fixture:
    """A synthetic *pristine* build plus the pins derived from it."""

    def __init__(self, version="26.1209.21633", named=False):
        names = ("q1", "q5", "q7", "q9") if named else None
        host_names = ("q2", "q3") if named else None
        self.version = version
        self.chunk = ("/.vite/build/early-bootstrap-777-deadbeefcafe.js" if named
                      else "/.vite/build/early-bootstrap-916-0458cb84703c8c0c.js")
        self.host = "/.vite/build/app-server-host.js"
        self.files = {
            "/package.json": json.dumps({"name": "openai-codex-electron",
                                         "version": version,
                                         "description": "Codex"}).encode(),
            self.chunk: chunk_js(names),
            self.host: host_js(host_names),
        }
        self.raw = build_asar(self.files)
        self.pins = {"schema": 1, "profiles": {version: self.profile()}}

    def profile(self) -> dict:
        asar = g.Asar(self.raw)
        edits, targets, _notes = g.discover_edits(asar)
        profile = {"runtime_version": "159.0.8154.59",
                   "pristine_sha256": hashlib.sha256(self.raw).hexdigest(),
                   "patched_sha256": "",
                   "targets": targets,
                   "edits": edits}
        with contextlib.redirect_stdout(io.StringIO()):
            patched = g.build_patched(g.Asar(self.raw), profile, quiet=True)
        profile["patched_sha256"] = hashlib.sha256(patched).hexdigest()
        return profile

    @property
    def patched(self) -> bytes:
        return g.build_patched(g.Asar(self.raw), self.pins["profiles"][self.version],
                               quiet=True)


class DiscoveryTests(unittest.TestCase):
    def test_finds_all_four_anchors(self):
        asar = g.Asar(Fixture().raw)
        edits, targets, notes = g.discover_edits(asar)
        self.assertEqual(len(edits), 4)
        self.assertEqual(len(notes), 4)
        self.assertEqual(set(targets), {e["file"] for e in edits})
        replacements = [e["replace"] for e in edits]
        self.assertTrue(any(r.startswith("setTrayThreads:") for r in replacements))
        self.assertTrue(any(r.startswith("notifyInternal") for r in replacements))
        self.assertTrue(any("process.env.GPTCLOSER_MINIMIZE" in r for r in replacements))
        self.assertTrue(any(e.get("optional") for e in edits))

    def test_renamed_build_is_rediscovered(self):
        """A new release renames the chunk file and every minified identifier."""
        fixture = Fixture(version="99.0.1", named=True)
        asar = g.Asar(fixture.raw)
        edits, _targets, _notes = g.discover_edits(asar)
        self.assertEqual(len(edits), 4)
        self.assertIn("q1", edits[0]["find"])          # the renamed predicate
        self.assertIn(fixture.chunk, [e["file"] for e in edits])
        patched = g.build_patched(asar, fixture.pins["profiles"]["99.0.1"], quiet=True)
        self.assertEqual(len(patched), len(fixture.raw))
        after = g.Asar(patched)
        self.assertEqual(g.edit_state(after, fixture.pins["profiles"]["99.0.1"]),
                         "patched")
        self.assertEqual(after.layout(), asar.layout())

    def test_anchor_names_are_not_hardcoded(self):
        """No minified identifier or build path may be baked into the code."""
        import ast
        tree = ast.parse(Path(g.__file__).read_text())
        literals = [n.value for n in ast.walk(tree)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        # the option name itself is semantic (that is where the predicate hangs off);
        # the minified identifiers and the build's file name must not be baked in
        for needle in ("eNw", "isReady()===!0}", "early-bootstrap-916", "acea3364"):
            hits = [s for s in literals if needle in s and s is not literals[0]]
            self.assertEqual(hits, [], f"{needle!r} is hardcoded in a string literal")

    def test_missing_anchor_is_refused(self):
        files = Fixture().files
        files[Fixture().host] = b"var nothing=1;\n"
        with self.assertRaises(g.BundleError):
            g.discover_edits(g.Asar(build_asar(files)))

    def test_missing_minimise_anchor_is_only_a_note(self):
        fixture = Fixture()
        files = dict(fixture.files)
        files[fixture.chunk] = files[fixture.chunk].replace(
            b"if(!t&&opt.canHideLastWindowToTray?.()===!0&&!t)",
            b"if(!t&&t!==!0)")
        edits, _targets, notes = g.discover_edits(g.Asar(build_asar(files)))
        self.assertEqual(len(edits), 3)
        self.assertTrue(any("minimise-to-taskbar edit unavailable" in n for n in notes))

    def test_already_patched_bundle_is_reported(self):
        fixture = Fixture()
        patched = fixture.patched
        with self.assertRaises(g.BundleError) as caught:
            g.discover_edits(g.Asar(patched))
        self.assertIn("already patched", str(caught.exception))


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.profile = self.fixture.pins["profiles"][self.fixture.version]

    def test_roundtrip(self):
        asar = g.Asar(self.fixture.raw)
        self.assertEqual(asar.read_file(self.fixture.chunk), chunk_js())
        self.assertEqual(g.edit_state(asar, self.profile), "pristine")
        self.assertEqual(asar.base + asar.data_end(), len(self.fixture.raw))
        self.assertEqual(asar.version()[0], "26.1209.21633")

    def test_patch_is_length_neutral(self):
        raw = self.fixture.raw
        patched = g.build_patched(g.Asar(raw), self.profile)
        after = g.Asar(patched)
        self.assertEqual(len(patched), len(raw))
        self.assertEqual(g.edit_state(after, self.profile), "patched")
        self.assertEqual(after.layout(), g.Asar(raw).layout())
        self.assertEqual(after.base, g.Asar(raw).base)
        for path in self.profile["targets"]:
            self.assertEqual(len(after.read_file(path)),
                             len(g.Asar(raw).read_file(path)))

    def test_integrity_digests_follow_content(self):
        asar = g.Asar(self.fixture.raw)
        before = asar.entries[self.fixture.chunk]["integrity"]["hash"]
        after = g.Asar(g.build_patched(g.Asar(self.fixture.raw), self.profile))
        content = after.read_file(self.fixture.chunk)
        self.assertNotEqual(after.entries[self.fixture.chunk]["integrity"]["hash"], before)
        self.assertEqual(after.entries[self.fixture.chunk]["integrity"]["hash"],
                         hashlib.sha256(content).hexdigest())
        self.assertEqual(after.entries[self.fixture.chunk]["integrity"]["blocks"],
                         integrity(content)["blocks"])

    def test_patching_twice_is_detected(self):
        once = g.build_patched(g.Asar(self.fixture.raw), self.profile)
        with self.assertRaises(g.BundleError):
            g.build_patched(g.Asar(once), self.profile)

    def test_unknown_anchors_are_refused(self):
        files = dict(self.fixture.files)
        files[self.fixture.chunk] = b"var x=1;\n"
        with self.assertRaises(g.BundleError):
            g.build_patched(g.Asar(build_asar(files)), self.profile)

    def test_trailing_bytes_are_refused(self):
        with self.assertRaises(g.BundleError):
            g.build_patched(g.Asar(self.fixture.raw + b"junk"), self.profile)

    def test_profile_sha_guards_the_pipeline(self):
        bad = dict(self.profile, patched_sha256="0" * 64)
        pins = {"schema": 1, "profiles": {self.fixture.version: bad}}
        tmp = Path(tempfile.mkdtemp(prefix="gptcloser-sha-"))
        try:
            bundle = tmp / "app.asar"
            bundle.write_bytes(self.fixture.raw)
            saved, g.PINS = g.PINS, tmp / "pins.json"
            g.write_pins(pins, g.PINS)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = g.main(["patch", "--asar", str(bundle), "--dry-run"])
            self.assertEqual(code, 1)
            self.assertIn("does not match the profile", out.getvalue())
        finally:
            g.PINS = saved
            shutil.rmtree(tmp, ignore_errors=True)


class ReclaimTests(unittest.TestCase):
    def test_comment_tail_is_reclaimed(self):
        text = "var a=1;\n//# sourceMappingURL=x.js.map"
        self.assertEqual(g.make_length_neutral(text, 0), text)
        self.assertEqual(g.make_length_neutral(text, 5), "var a=1;\n//# sourceMappingURL=x.j")

    def test_blank_lines_are_reclaimed_after_statement_end(self):
        self.assertEqual(g.make_length_neutral("var a=1;\n\nvar b=2;", 1),
                         "var a=1;\nvar b=2;")

    def test_insufficient_budget_raises(self):
        with self.assertRaises(g.BundleError):
            g.make_length_neutral("var a=1;", 3)

    def test_double_newline_inside_text_is_not_touched(self):
        self.assertIn('"a\n\nb"', g.make_length_neutral('var s="a\n\nb";\n//# comment', 3))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.tmp = Path(tempfile.mkdtemp(prefix="gptcloser-cli-"))
        self.bundle = self.tmp / "app.asar"
        self.pristine = self.tmp / "pristine.asar"
        self.backup = self.tmp / "backup.asar"
        self.bundle.write_bytes(self.fixture.raw)
        self.pristine.write_bytes(self.fixture.raw)
        self.saved_pins, self.saved_backups = g.PINS, g.BACKUP_DIR
        self.saved_running, g.app_running = g.app_running, lambda: []
        g.PINS = self.tmp / "pins.json"
        g.BACKUP_DIR = self.tmp / "backups"
        g.write_pins(self.fixture.pins, g.PINS)

    def tearDown(self):
        g.PINS, g.BACKUP_DIR = self.saved_pins, self.saved_backups
        g.app_running = self.saved_running
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = g.main([*argv, "--asar", str(self.bundle)])
        self.output = out.getvalue() + err.getvalue()
        return code

    def test_status_survives_backups_from_other_versions(self):
        """A backup of a different app build must not crash backup discovery."""
        g.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stale = g.BACKUP_DIR / "app.asar.deadbeef0000.orig"
        other = Fixture(version="26.1.1", named=True)      # different chunk file entirely
        stale.write_bytes(other.raw)
        self.assertEqual(self.run_cli("status"), 0)
        self.assertIn("state    pristine", self.output)

    def test_status_reports_pristine(self):
        self.assertEqual(self.run_cli("status"), 0)
        self.assertIn("state    pristine", self.output)
        self.assertIn("pinned build ok", self.output)

    def test_patch_dry_run_leaves_bundle_alone(self):
        before = self.bundle.read_bytes()
        self.assertEqual(self.run_cli("patch", "--dry-run"), 0)
        self.assertEqual(self.bundle.read_bytes(), before)
        self.assertIn("verified", self.output)

    def test_patch_then_verify_then_revert(self):
        self.assertEqual(self.run_cli("backup", "--from", str(self.pristine),
                                      "--backup", str(self.backup)), 0)
        self.assertEqual(self.run_cli("patch"), 0)
        profile = self.fixture.pins["profiles"][self.fixture.version]
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes()), profile), "patched")
        self.assertEqual(self.run_cli("verify"), 0)
        self.assertEqual(self.run_cli("revert", "--backup", str(self.backup)), 0)
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes()), profile), "pristine")

    def test_patch_is_idempotent(self):
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertIn("already patched", self.output)

    def test_revert_without_backup_fails(self):
        self.assertEqual(self.run_cli("revert"), 2)

    def test_backup_refuses_patched_source(self):
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertEqual(self.run_cli("backup", "--from", str(self.bundle),
                                      "--backup", str(self.backup)), 3)

    def test_verify_rejects_pristine_bundle(self):
        self.assertEqual(self.run_cli("verify"), 1)


class VersionPinTests(unittest.TestCase):
    """No profile for a build means no patch, unless the operator insists."""

    def setUp(self):
        self.fixture = Fixture()                       # pinned 26.1209.21633
        self.other = Fixture(version="26.9999.9999")   # build we never pinned
        self.tmp = Path(tempfile.mkdtemp(prefix="gptcloser-version-"))
        self.bundle = self.tmp / "app.asar"
        self.bundle.write_bytes(self.other.raw)
        self.saved_pins, self.saved_backups = g.PINS, g.BACKUP_DIR
        self.saved_running, g.app_running = g.app_running, lambda: []
        g.PINS = self.tmp / "pins.json"
        g.BACKUP_DIR = self.tmp / "backups"
        g.write_pins(self.fixture.pins, g.PINS)

    def tearDown(self):
        g.PINS, g.BACKUP_DIR = self.saved_pins, self.saved_backups
        g.app_running = self.saved_running
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = g.main([*argv, "--asar", str(self.bundle)])
        self.output = out.getvalue() + err.getvalue()
        return code

    def test_unpinned_version_is_refused(self):
        before = self.bundle.read_bytes()
        self.assertEqual(self.run_cli("patch"), 1)
        self.assertIn("no profile for chatgpt 26.9999.9999", self.output)
        self.assertEqual(self.bundle.read_bytes(), before)

    def test_unpinned_version_can_be_forced(self):
        # the synthetic "other" build happens to share bytes and anchors with the pinned
        # profile, so forcing the version gate is enough to patch it
        self.assertEqual(self.run_cli("patch", "--allow-unsupported-version"), 0)
        self.assertIn("warning: --allow-unsupported-version", self.output)
        profile = self.fixture.pins["profiles"]["26.1209.21633"]
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes()), profile), "patched")

    def test_damaged_patch_surface_is_refused_even_when_forced(self):
        damaged = dict(self.other.files)
        damaged[self.other.chunk] = damaged[self.other.chunk].replace(
            b"function eNw(){return eNg&&eNd?.isReady()===!0}", b"function eNw(){return !1}")
        self.bundle.write_bytes(build_asar(damaged))
        self.assertEqual(self.run_cli("patch", "--allow-unsupported-version"), 3)
        self.assertIn("refusing (use --force to override)", self.output)

    def test_status_and_verify_report_the_gap(self):
        self.assertEqual(self.run_cli("status"), 0)
        self.assertIn("MISMATCH", self.output)
        self.assertEqual(self.run_cli("verify"), 1)
        self.assertIn("no profile", self.output)

    def test_reanchor_adds_the_profile_then_patching_works(self):
        self.assertEqual(self.run_cli("reanchor", "--write"), 0)
        pins = json.loads(g.PINS.read_text())
        self.assertIn("26.9999.9999", pins["profiles"])
        self.assertEqual(self.run_cli("patch"), 0)
        profile = pins["profiles"]["26.9999.9999"]
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes()), profile), "patched")
        self.assertEqual(self.run_cli("verify"), 0)

    def test_reanchor_is_idempotent(self):
        self.assertEqual(self.run_cli("reanchor", "--write"), 0)
        self.assertEqual(self.run_cli("reanchor", "--write"), 0)
        self.assertIn("already pinned", self.output)


class PublishedPinsTests(unittest.TestCase):
    """The shipped pins.json must stay coherent with the code that reads it."""

    def test_every_profile_is_well_formed(self):
        pins = json.loads((HERE.parent / "pins.json").read_text())
        self.assertEqual(pins["schema"], 1)
        self.assertTrue(pins["profiles"])
        for version, profile in pins["profiles"].items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+")
            for key in ("pristine_sha256", "patched_sha256"):
                self.assertRegex(profile[key], r"^[0-9a-f]{64}$")
            self.assertTrue(profile["targets"])
            self.assertIn(len(profile["edits"]), (3, 4))
            for edit in profile["edits"]:
                self.assertIn(edit["file"], profile["targets"])
                self.assertIn("find", edit)
                self.assertIn("replace", edit)
                self.assertNotEqual(edit["find"], edit["replace"])
            self.assertRegex(profile["runtime_version"], r"^\d+\.\d+\.")

    def test_profiles_are_sorted_and_unique(self):
        pins = json.loads((HERE.parent / "pins.json").read_text())
        versions = list(pins["profiles"])
        self.assertEqual(versions, sorted(versions, key=g.version_key))


if __name__ == "__main__":
    unittest.main(verbosity=2)
