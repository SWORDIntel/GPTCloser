#!/usr/bin/env python3
"""Offline tests for gptcloser: they build throw-away asar archives, never touch the
installed bundle.

    python3 tests/test_gptcloser.py        (or: make test)
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import gptcloser as g  # noqa: E402

BLOCK = g.BLOCK


def js_chunk(patched_hint: str = "pristine") -> bytes:
    """A minimal but parseable stand-in for the main bundle chunk."""
    if patched_hint == "pristine":
        body = (
            "var P=null,eNg=null,eNd=null;\n"
            f"{g.A_OLD}\n"
            "var z={"
            f"{g.B_OLD}[])){{}}}}}};\n"
        )
    else:
        body = (
            "var P=null,eNg=null,eNd=null;\n"
            f"{g.A_NEW}\n"
            "var z={"
            f"{g.B_NEW}[])){{}}}}}};\n"
        )
    filler = "".join(f"var f{i}=1;\n\n" for i in range(80))
    return (body + filler + "//# sourceMappingURL=early-bootstrap-916-test.js.map").encode()


def js_host(patched_hint: str = "pristine") -> bytes:
    if patched_hint == "pristine":
        head = f"class H{{{g.C_OLD}handlers)){{}}}}}}\n"
    else:
        head = f"class H{{{g.C_NEW}handlers)){{}}}}}}\n"
    filler = "".join(f"var h{i}=1;\n\n" for i in range(80))
    return (head + filler + "//# sourceMappingURL=app-server-host.js.map\n"
            "//# debugId=00000000-0000-0000-0000-000000000000\n").encode()


def integrity(data: bytes, block: int = BLOCK) -> dict:
    blocks = [hashlib.sha256(data[i:i + block]).hexdigest()
              for i in range(0, len(data), block)]
    return {"algorithm": "SHA256", "hash": hashlib.sha256(data).hexdigest(),
            "blockSize": block, "blocks": blocks}


def build_asar(files: dict[str, bytes]) -> bytes:
    """Serialise {path: bytes} into an asar image with integrity metadata."""
    tree = {"files": {}}
    layout = []
    offset = 0
    for path, data in files.items():
        size = len(data)
        layout.append((path, data, offset, size))
        offset += size
    for path, _data, off, size in layout:
        node = tree
        parts = [p for p in path.split("/") if p]
        for part in parts[:-1]:
            node = node["files"].setdefault(part, {"files": {}})
        node["files"][parts[-1]] = {
            "size": size, "offset": str(off),
            "integrity": integrity(next(d for p, d, _o, _s in layout if p == path)),
        }
    header = json.dumps(tree, separators=(",", ":")).encode()
    jl = len(header)
    head = struct.pack("<IIII", 4, jl + 11, jl + 7, jl) + header
    head += b"\x00" * ((-len(head)) % 4)
    return head + b"".join(d for _p, d, _o, _s in layout)


def standard_files(patched: str = "pristine") -> dict[str, bytes]:
    return {
        "/package.json": json.dumps(
            {"name": "openai-codex-electron", "version": "26.1209.21633",
             "description": "Codex"}).encode(),
        g.CHUNK: js_chunk(patched),
        g.HOST: js_host(patched),
    }


class BundleTests(unittest.TestCase):
    def test_roundtrip(self):
        raw = build_asar(standard_files())
        asar = g.Asar(raw)
        self.assertEqual(asar.read_file(g.CHUNK), js_chunk())
        self.assertEqual(g.edit_state(asar), "pristine")
        self.assertEqual(asar.base + asar.data_end(), len(raw))
        ver, desc = asar.version()
        self.assertEqual(ver, "26.1209.21633")
        self.assertEqual(desc, "Codex")

    def test_patch_is_length_neutral(self):
        raw = build_asar(standard_files())
        asar = g.Asar(raw)
        patched = g.build_patched(asar)
        self.assertEqual(len(patched), len(raw), "archive size must not change")
        after = g.Asar(patched)
        self.assertEqual(g.edit_state(after), "patched")
        self.assertEqual(after.layout(), g.Asar(raw).layout(),
                         "no entry may move (baked absolute offsets)")
        self.assertEqual(after.base, g.Asar(raw).base, "header length must not change")
        for path in g.EDITS:
            self.assertEqual(len(after.read_file(path)), len(g.Asar(raw).read_file(path)))

    def test_integrity_digests_follow_content(self):
        raw = build_asar(standard_files())
        asar = g.Asar(raw)
        before = asar.entries[g.CHUNK]["integrity"]["hash"]
        patched = g.build_patched(asar)
        after = g.Asar(patched)
        content = after.read_file(g.CHUNK)
        self.assertNotEqual(after.entries[g.CHUNK]["integrity"]["hash"], before)
        self.assertEqual(after.entries[g.CHUNK]["integrity"]["hash"],
                         hashlib.sha256(content).hexdigest())
        self.assertEqual(after.entries[g.CHUNK]["integrity"]["blocks"],
                         integrity(content)["blocks"])

    def test_patching_twice_is_detected(self):
        asar = g.Asar(build_asar(standard_files()))
        once = g.build_patched(asar)
        twice = g.Asar(once)
        self.assertEqual(g.edit_state(twice), "patched")
        with self.assertRaises(g.BundleError):
            g.build_patched(twice)

    def test_unknown_bundle_is_refused(self):
        files = standard_files()
        files[g.CHUNK] = b"var x=1;\n"
        with self.assertRaises(g.BundleError):
            g.build_patched(g.Asar(build_asar(files)))

    def test_trailing_bytes_are_refused(self):
        raw = build_asar(standard_files()) + b"junk"
        with self.assertRaises(g.BundleError):
            g.build_patched(g.Asar(raw))


class ReclaimTests(unittest.TestCase):
    def test_comment_tail_is_reclaimed(self):
        text = "var a=1;\n//# sourceMappingURL=x.js.map"
        self.assertEqual(g.make_length_neutral(text, 0), text)
        # bytes are taken from the end so the comment stays a comment
        self.assertEqual(g.make_length_neutral(text, 5),
                         "var a=1;\n//# sourceMappingURL=x.j")

    def test_blank_lines_are_reclaimed_after_statement_end(self):
        text = "var a=1;\n\nvar b=2;"
        self.assertEqual(g.make_length_neutral(text, 1), "var a=1;\nvar b=2;")

    def test_insufficient_budget_raises(self):
        with self.assertRaises(g.BundleError):
            g.make_length_neutral("var a=1;", 3)

    def test_double_newline_inside_text_is_not_touched(self):
        text = 'var s="a\n\nb";\n//# comment'
        # a newline pair not preceded by ; } ) ] must be left alone
        out = g.make_length_neutral(text, 3)
        self.assertIn('"a\n\nb"', out)


def unsupported_asar(version: str) -> bytes:
    files = standard_files()
    files["/package.json"] = json.dumps(
        {"name": "openai-codex-electron", "version": version,
         "description": "Codex"}).encode()
    return build_asar(files)


class VersionPinTests(unittest.TestCase):
    """The patcher is pinned to one build; anything else is refused."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gptcloser-version-"))
        self.bundle = self.tmp / "app.asar"
        self._profile = g.PROFILE
        self._backup = g.BACKUP_DIR
        g.BACKUP_DIR = self.tmp / "backups"
        pristine = build_asar(standard_files())
        with contextlib.redirect_stdout(io.StringIO()):
            patched = g.build_patched(g.Asar(pristine))
        g.PROFILE = {
            "package_version": "26.1209.21633",
            "runtime_version": "159.0.8154.59",
            "pristine_sha256": hashlib.sha256(pristine).hexdigest(),
            "patched_sha256": hashlib.sha256(patched).hexdigest(),
            "targets": {g.CHUNK: len(js_chunk()), g.HOST: len(js_host())},
        }

    def tearDown(self):
        g.PROFILE = self._profile
        g.BACKUP_DIR = self._backup
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = g.main([*argv, "--asar", str(self.bundle)])
            finally:
                self.output = out.getvalue() + err.getvalue()
        return code

    def test_other_app_version_is_refused(self):
        self.bundle.write_bytes(unsupported_asar("26.9999.9999"))
        before = self.bundle.read_bytes()
        self.assertEqual(self.run_cli("patch"), 1)
        self.assertIn("unsupported bundle", self.output)
        self.assertEqual(self.bundle.read_bytes(), before)

    def test_other_app_version_can_be_forced_deliberately(self):
        self.bundle.write_bytes(unsupported_asar("26.9999.9999"))
        self.assertEqual(self.run_cli("patch", "--allow-unsupported-version"), 0)
        self.assertIn("warning: --allow-unsupported-version", self.output)
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes())), "patched")

    def test_unpinned_bytes_are_refused_even_at_the_right_version(self):
        files = standard_files()
        files[g.CHUNK] = files[g.CHUNK].replace(b"var f0=1;", b"var f0=2;")
        self.bundle.write_bytes(build_asar(files))
        self.assertEqual(self.run_cli("patch"), 1)
        self.assertIn("not the pinned pristine build", self.output)

    def test_status_and_verify_report_the_mismatch(self):
        self.bundle.write_bytes(unsupported_asar("26.9999.9999"))
        self.assertEqual(self.run_cli("status"), 0)
        self.assertIn("MISMATCH", self.output)
        self.assertEqual(self.run_cli("verify"), 1)
        self.assertIn("unsupported bundle", self.output)

    def test_matching_build_passes_the_gate(self):
        self.bundle.write_bytes(build_asar(standard_files()))
        self.assertEqual(self.run_cli("status"), 0)
        self.assertIn("pinned build ok", self.output)


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._profile = g.PROFILE
        pristine = build_asar(standard_files())
        with contextlib.redirect_stdout(io.StringIO()):
            patched = g.build_patched(g.Asar(pristine))
        g.PROFILE = {
            "package_version": "26.1209.21633",
            "runtime_version": "159.0.8154.59",
            "pristine_sha256": hashlib.sha256(pristine).hexdigest(),
            "patched_sha256": hashlib.sha256(patched).hexdigest(),
            "targets": {g.CHUNK: len(js_chunk()), g.HOST: len(js_host())},
        }

    @classmethod
    def tearDownClass(cls):
        g.PROFILE = cls._profile

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gptcloser-test-"))
        self.bundle = self.tmp / "app.asar"
        self.pristine = self.tmp / "pristine.asar"
        self.bundle.write_bytes(build_asar(standard_files()))
        self.pristine.write_bytes(build_asar(standard_files()))
        self.backup = self.tmp / "backup.asar"
        self._real_backup_dir = g.BACKUP_DIR
        g.BACKUP_DIR = self.tmp / "backups"

    def tearDown(self):
        g.BACKUP_DIR = self._real_backup_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = g.main([*argv, "--asar", str(self.bundle)])
        self.output = out.getvalue() + err.getvalue()
        return code

    def test_status_reports_pristine(self):
        self.assertEqual(self.run_cli("status"), 0)

    def test_patch_dry_run_leaves_bundle_alone(self):
        before = self.bundle.read_bytes()
        self.assertEqual(self.run_cli("patch", "--dry-run"), 0)
        self.assertEqual(self.bundle.read_bytes(), before)
        self.assertIn("verified", self.output)

    def test_patch_then_verify_then_revert(self):
        self.assertEqual(self.run_cli("backup", "--from", str(self.pristine),
                                      "--backup", str(self.backup)), 0)
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes())), "patched")
        self.assertEqual(self.run_cli("verify"), 0)
        self.assertEqual(self.run_cli("revert", "--backup", str(self.backup)), 0)
        self.assertEqual(g.edit_state(g.Asar(self.bundle.read_bytes())), "pristine")

    def test_patch_is_idempotent(self):
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertEqual(self.run_cli("patch"), 0)   # second run is a no-op

    def test_revert_without_backup_fails(self):
        self.assertEqual(self.run_cli("revert"), 2)

    def test_backup_refuses_patched_source(self):
        self.assertEqual(self.run_cli("patch"), 0)
        self.assertEqual(self.run_cli("backup", "--from", str(self.bundle),
                                      "--backup", str(self.backup)), 3)

    def test_verify_rejects_pristine_bundle(self):
        self.assertEqual(self.run_cli("verify"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
