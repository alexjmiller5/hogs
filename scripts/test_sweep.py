"""Fixture-only CLI tests. No real lsof, cleanup roots, uv cache or credentials."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "sweep.py"
DAY = 86400


def age(path, days):
    for base, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(Path(base) / name, (time.time() - days * DAY,) * 2, follow_symlinks=False)
    os.utime(path, (time.time() - days * DAY,) * 2, follow_symlinks=False)


def make(path, days):
    path.mkdir(parents=True)
    (path / "f").write_text("fixture")
    age(path, days)
    return path


class SweeperTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "bin").mkdir()
        self.clones = self.root / "folders/X/com.google.Chrome.code_sign_clone"
        self.dd = self.root / "home/Library/Developer/Xcode/DerivedData"
        self.old = make(self.clones / "code_sign_clone.old", 2)
        self.open = make(self.clones / "code_sign_clone.inuse", 2)
        self.fresh = make(self.clones / "code_sign_clone.fresh", 0.1)
        self.pending = make(self.clones / "code_sign_clone.pending", 2)
        (self.pending / ".pending").write_text("")
        age(self.pending, 2)
        self.old_dd = make(self.dd / "Old-fixture", 20)
        self.open_dd = make(self.dd / "Open-fixture", 20)
        self.active_dd = make(self.dd / "Active-fixture", 20)
        make(self.active_dd / "Build", 1)
        os.utime(self.active_dd, (time.time() - 20 * DAY,) * 2)
        self.outside = make(self.root / "outside", 30)
        (self.dd / "symlink").symlink_to(self.outside)
        self.calls = self.root / "calls"
        code = '''import json,os,pathlib,sys,time
name=pathlib.Path(sys.argv[0]).name
with open(os.environ["CALLS"],"a") as f:f.write(json.dumps([name,*sys.argv[1:]])+"\\n")
mode=os.environ.get(name.upper()+"_MODE", "")
if mode=="timeout":time.sleep(10)
if mode=="stderr":print("fixture access warning",file=sys.stderr);sys.exit(1)
if mode=="error":sys.exit(2)
if name=="getconf":print(os.environ["FIXTURE_TEMP"])
elif name=="uv":sys.exit(0)
elif name=="lsof":
 if mode=="malformed":print("not a field inventory");sys.exit(0)
 if mode=="truncated":
  sys.stdout.write("p123\\0\\nn/valid-prefix\\0\\nn"+os.environ["TRUNCATED_PATH"]);sys.exit(0)
 if mode=="mixed_malformed":
  sys.stdout.write("p123\\0\\nn/valid-prefix\\0\\nzbad\\0\\n");sys.exit(0)
 if mode=="touch":os.utime(os.environ["TOUCH_PATH"],None)
 if mode=="symlink_root":
  root=pathlib.Path(os.environ["SWAP_ROOT"])
  root.rename(root.with_name(root.name+".saved"))
  root.symlink_to(os.environ["SWAP_TARGET"])
 paths=json.loads(os.environ["OPEN_PATHS"])
 if paths:
  sys.stdout.write("p123\\0\\n"+("f1\\0n\\0\\n" if mode=="nameless" else "")+"".join("n"+p+"\\0\\n" for p in paths))
 else:sys.exit(1)
'''
        for name in ("getconf", "lsof", "uv"):
            p = self.root / "bin" / name
            p.write_text(f"#!{sys.executable}\n" + code)
            p.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.root / "home"),
                    "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"],
                    "CALLS": str(self.calls), "FIXTURE_TEMP": str(self.root / "folders/T/"),
                    "OPEN_PATHS": json.dumps([str(self.open / "f"), str(self.open_dd / "f")])}

    def run_sweeper(self, *args, **env):
        r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                           env=self.env | env, timeout=10)
        return r

    def calls_for(self, name):
        return [r for r in map(json.loads, self.calls.read_text().splitlines()) if r[0] == name]

    def summary(self, r):
        records = [json.loads(line) for line in r.stdout.splitlines()]
        return next(v for v in records if v.get("event") == "summary")

    def test_twelve_hour_chrome_window(self):
        age(self.old, 12.1 / 24)
        age(self.fresh, 11.9 / 24)
        age(self.open, 13 / 24)
        r = self.run_sweeper("--chrome-only", "--chrome-hours", "12")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.fresh.exists() and self.open.exists())

    def test_existing_scopes_age_in_use_symlinks_and_pending(self):
        r = self.run_sweeper()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertFalse(self.old.exists(), r.stdout)
        self.assertFalse(self.old_dd.exists(), r.stdout)
        for p in (self.open, self.open_dd, self.fresh, self.pending, self.active_dd, self.outside, self.dd / "symlink"):
            self.assertTrue(p.exists(), (p, r.stdout))
        self.assertEqual(len(self.calls_for("lsof")), 1)
        self.assertEqual(self.calls_for("uv"), [])
        summary = self.summary(r)
        self.assertEqual(summary["removed"], 2)
        self.assertEqual(summary["working_target_gib"], 25)
        self.assertIn(summary["target_status"], ("below_working_target", "at_or_above_working_target"))
        self.assertIn("free_before_bytes", summary)
        self.assertIn("free_after_bytes", summary)
        self.assertEqual(summary["errors"], 0)
        self.assertGreater(summary["at"], time.time() - 60)

    def test_dry_run_and_explicit_protected_path(self):
        r = self.run_sweeper("--dry-run", "--protect-path", str(self.old_dd))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(self.old.exists() and self.old_dd.exists())
        summary = self.summary(r)
        self.assertEqual(summary["would_remove"], 1)
        self.assertEqual(summary["removed"], 0)

    def test_unknown_inventory_never_deletes(self):
        for mode in ("stderr", "error", "malformed"):
            with self.subTest(mode=mode):
                r = self.run_sweeper(LSOF_MODE=mode)
                self.assertNotEqual(r.returncode, 0)
                self.assertTrue(self.old.exists() and self.old_dd.exists(), r.stdout)
                self.assertGreater(self.summary(r)["errors"], 0)

    def test_inventory_and_getconf_waits_are_bounded(self):
        for command in ("LSOF_MODE", "GETCONF_MODE"):
            with self.subTest(command=command):
                start = time.monotonic()
                r = self.run_sweeper("--command-timeout", "0.2", **{command: "timeout"})
                self.assertLess(time.monotonic() - start, 2)
                self.assertNotEqual(r.returncode, 0)
                self.assertTrue(self.old.exists(), r.stdout)

    def test_rechecks_recent_changes_before_removal(self):
        r = self.run_sweeper(LSOF_MODE="touch", TOUCH_PATH=str(self.old / "f"))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(self.old.exists(), r.stdout)

    def test_replaced_root_never_reaches_outside_selection(self):
        outside_clone = make(self.outside / "code_sign_clone.old", 2)
        r = self.run_sweeper(LSOF_MODE="symlink_root", SWAP_ROOT=str(self.clones), SWAP_TARGET=str(self.outside))
        self.assertTrue(outside_clone.exists(), r.stdout)
        self.assertTrue((self.outside / "f").exists())

    def test_nameless_records_preserve_usable_inventory(self):
        r = self.run_sweeper(LSOF_MODE="nameless")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertFalse(self.old.exists(), r.stdout)
        self.assertFalse(self.old_dd.exists(), r.stdout)
        self.assertTrue(self.open.exists() and self.open_dd.exists(), r.stdout)
        self.assertEqual(self.summary(r)["errors"], 0)

    def test_truncated_or_mixed_inventory_is_unknown(self):
        for mode in ("truncated", "mixed_malformed"):
            with self.subTest(mode=mode):
                r = self.run_sweeper(LSOF_MODE=mode, TRUNCATED_PATH=str(self.old)[:-1])
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertTrue(self.old.exists() and self.old_dd.exists(), r.stdout)
                self.assertGreater(self.summary(r)["errors"], 0)

    def test_root_replaced_during_final_age_walk_is_retained(self):
        outside_clone = make(self.outside / "code_sign_clone.old", 2)
        spec = importlib.util.spec_from_file_location("fixture_sweeper", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original_walk = os.walk
        old_walks = 0

        def walk_then_replace(path, *args, **kwargs):
            nonlocal old_walks
            yield from original_walk(path, *args, **kwargs)
            if Path(path) == self.old:
                old_walks += 1
                if old_walks == 2:
                    self.clones.rename(self.clones.with_name(self.clones.name + ".saved"))
                    self.clones.symlink_to(self.outside)

        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", [str(SCRIPT)]), \
                mock.patch.object(module.os, "walk", side_effect=walk_then_replace), contextlib.redirect_stdout(output):
            module.main()
        self.assertEqual(old_walks, 2)
        self.assertTrue(outside_clone.exists(), output.getvalue())
        self.assertTrue((self.clones.with_name(self.clones.name + ".saved") / self.old.name).exists(), output.getvalue())

    def test_candidate_replaced_during_final_age_walk_is_retained(self):
        spec = importlib.util.spec_from_file_location("fixture_sweeper", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original_walk = os.walk
        old_walks = 0

        def walk_then_replace(path, *args, **kwargs):
            nonlocal old_walks
            yield from original_walk(path, *args, **kwargs)
            if Path(path) == self.old:
                old_walks += 1
                if old_walks == 2:
                    self.old.rename(self.old.with_name(self.old.name + ".saved"))
                    self.old.mkdir()
                    (self.old / "f").write_text("replacement fixture")
                    for entry in (self.old / "f", self.old):
                        os.utime(entry, (time.time() - 2 * DAY,) * 2)

        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", [str(SCRIPT)]), \
                mock.patch.object(module.os, "walk", side_effect=walk_then_replace), contextlib.redirect_stdout(output):
            module.main()
        self.assertEqual(old_walks, 2)
        self.assertTrue(self.old.exists(), output.getvalue())

    def test_effect_uses_verified_root_descriptor(self):
        outside_clone = make(self.outside / "code_sign_clone.old", 2)
        spec = importlib.util.spec_from_file_location("fixture_sweeper", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original_remove = module.shutil.rmtree
        replacements = 0

        def replace_then_remove(path, *args, **kwargs):
            nonlocal replacements
            if Path(path).name == self.old.name:
                replacements += 1
                self.clones.rename(self.clones.with_name(self.clones.name + ".saved"))
                self.clones.symlink_to(self.outside)
            return original_remove(path, *args, **kwargs)

        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", [str(SCRIPT)]), \
                mock.patch.object(module.shutil, "rmtree", side_effect=replace_then_remove), contextlib.redirect_stdout(output):
            module.main()
        self.assertEqual(replacements, 1)
        self.assertTrue(outside_clone.exists(), output.getvalue())

    def test_keep_marker_is_retained(self):
        (self.old_dd / ".keep").write_text("")
        age(self.old_dd, 20)
        r = self.run_sweeper()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(self.old_dd.exists(), r.stdout)

    def test_chrome_only_never_removes_derived_data(self):
        r = self.run_sweeper("--chrome-only")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.old_dd.exists())

    def test_supported_uv_prune_is_opt_in_and_bounded(self):
        r = self.run_sweeper("--prune-uv-cache")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.calls_for("uv"), [["uv", "cache", "prune"]])
        r = self.run_sweeper("--prune-uv-cache", "--command-timeout", "0.2", UV_MODE="timeout")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_sweeper("--prune-uv-cache", "--dry-run")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(self.calls_for("uv")), 2)


if __name__ == "__main__":
    unittest.main()
