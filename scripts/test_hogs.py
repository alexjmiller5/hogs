import importlib.util
import io
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HOME = str(Path.home())
SCRIPT = Path(__file__).with_name("hogs.py")
spec = importlib.util.spec_from_file_location("hogs", SCRIPT)
hogs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hogs)

OWN = [
    hogs.Rule("SAFE", "~/.local/state/backup/cache", "", idle=("backup-tool",)),
    hogs.Rule("KEEP", "~/.local/state/backup", ""),
    hogs.Rule("KEEP", "~/.local/state/app/outbox", ""),
    hogs.Rule("ASK", "~/.local/state/scratch/*", ""),
    hogs.Rule("ASK", "~/.local/state/scratch", ""),
    hogs.Rule("ASK", "~/.local/state/*", ""),
]


def expanded(home, user):
    return [hogs.expand(rule, home, user) for rule in OWN + hogs.RULES]


RULES = expanded("/Users/u", "/private/var/folders/a/b")


def rows(sizes, root, minimum=100):
    children = {}
    for path in sizes:
        children.setdefault(str(Path(path).parent), []).append(path)
    return {r["path"]: (r["verdict"], r["bytes"])
            for r in hogs.attribute(root, sizes, children, RULES, minimum)}


class Hogs(unittest.TestCase):
    def test_star_stays_within_one_component(self):
        self.assertEqual(hogs.classify("/Users/u/.cache/x", RULES).verdict, "ASK")
        self.assertIsNone(hogs.classify("/Users/u/.cache/x/y", RULES))
        self.assertIsNone(hogs.classify("/elsewhere/Users/u/.cache/x", RULES))

    def test_specific_rule_wins(self):
        self.assertEqual(hogs.classify("/Users/u/.cache/uv", RULES).verdict, "SAFE")
        self.assertEqual(hogs.classify("/Users/u/.local/state/backup", RULES).verdict, "KEEP")

    def test_nested_rule_is_subtracted_from_its_parent(self):
        state = "/Users/u/.local/state/backup"
        self.assertEqual(rows({state: 1000, state + "/cache": 300, state + "/snapshot": 700}, state),
                         {state: ("KEEP", 700), state + "/cache": ("SAFE", 300)})

    def test_unknown_reports_deepest_large_folder_once(self):
        self.assertEqual(rows({"/Users/u/w": 1000, "/Users/u/w/a": 950, "/Users/u/w/a/b": 940}, "/Users/u/w"),
                         {"/Users/u/w/a/b": ("LOOK", 940)})

    def test_safe_items_list_at_a_fifth_of_the_minimum(self):
        self.assertEqual(rows({"/Users/u/.npm": 25}, "/Users/u/.npm"), {"/Users/u/.npm": ("SAFE", 25)})
        self.assertEqual(rows({"/Users/u/Downloads": 25}, "/Users/u/Downloads"), {})

    def test_du_paths_with_spaces(self):
        self.assertEqual(hogs.parse_du("8\t/a b/c\ngarbage\n"), {"/a b/c": 8192})

    def test_busy_matches_executables_not_substrings(self):
        self.assertEqual(hogs.busy("/nix/store/x/bin/nix-store --gc\n/bin/nix store gc\nvim restic-notes\n"
                                   "npm exec server\nbun run watch\n/x/uv sync\n"),
                         ["nix", "nix-store", "uv"])


class Config(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as handle:
            handle.write(text)
            handle.flush()
            return hogs.load_rules(handle.name, "/Users/u", "/tmp/u")

    def rule(self, verdict="ASK", path="~/x", extra=""):
        return f'[[rules]]\nverdict = "{verdict}"\npath = "{path}"\nnote = "n"\n{extra}\n'

    def test_own_rules_win_over_built_in_ones(self):
        rules = self.load(self.rule("KEEP", "~/.npm"))
        self.assertEqual(hogs.classify("/Users/u/.npm", rules).verdict, "KEEP")
        self.assertEqual(hogs.classify("/Users/u/.cache/uv", rules).verdict, "SAFE")

    def test_command_and_idle(self):
        rule = self.load(self.rule(extra='command = ["t", "clean"]\nidle = ["t"]'))[0]
        self.assertEqual((rule.command, rule.idle), (("t", "clean"), ("t",)))

    def test_bad_config_stops(self):
        for text in (self.rule("DELETE"), self.rule(path="x"), self.rule(path="~/a/../.."), self.rule(extra='idle = "t"'),
                     self.rule(extra="typo = 1"), "rule = 1", "[[rules]]\npath = '~/x'", "not toml"):
            with self.assertRaises(SystemExit, msg=text):
                self.load(text)
        with self.assertRaises(SystemExit):
            hogs.load_rules("/nonexistent/config.toml")

    def test_home_itself_can_never_be_offered(self):
        for path in ("~", "~/", "/", "/Users", "/Users/*", "/*/u"):
            with self.assertRaises(SystemExit, msg=path):
                self.load(self.rule("ASK", path))
        self.load(self.rule("KEEP", "~"))


class Contract(unittest.TestCase):
    """What scripts and agents rely on."""

    def run_cli(self, *args, **env):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={**os.environ, **env})

    def test_help_and_version(self):
        self.assertIn("examples:", self.run_cli("--help").stdout)
        self.assertEqual(self.run_cli("--version").stdout, f"hogs {hogs.VERSION}\n")

    def test_wrong_usage_exits_2_on_stderr(self):
        for args in (["nope"], ["--yes"], ["clean", "--js"], ["clean", "safe", "--pick"], ["clean", "--json"]):
            done = self.run_cli(*args)
            self.assertEqual((done.returncode, done.stdout), (2, ""), args)

    def test_bad_config_is_one_line(self):
        done = self.run_cli(HOGS_CONFIG="/nonexistent.toml")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (1, "", "hogs: no config at /nonexistent.toml\n"))

    def test_progress_is_silent_without_a_terminal(self):
        with patch.object(hogs.sys, "stderr", io.StringIO()) as err:
            hogs.show_line({"free": 5 * hogs.GB}, 1, 2, ["/a"])
            self.assertEqual(err.getvalue(), "")
            err.isatty = lambda: True
            hogs.show_line({"free": 5 * hogs.GB}, 1, 2, ["/a"])
            self.assertIn("5.0 GB free", err.getvalue())


class Live(unittest.TestCase):
    def test_sections_fill_in_as_folders_finish(self):
        seen = []
        disk = {"free": 1, "total": 2, "data_used": 100, "nix_used": 0}
        sizes = {HOME + "/Downloads": 40, HOME + "/.npm": 30}
        with patch.object(hogs, "disk", return_value=disk), patch.object(hogs, "processes", return_value=""), \
                patch.object(hogs, "targets", return_value=list(sizes)), \
                patch.object(hogs, "measure", side_effect=lambda root, _: ({root: sizes[root]}, True)):
            report = hogs.collect(10, 1, hogs.load_rules("/dev/null"), lambda r, *state: seen.append((len(r["items"]), state[0])))
        self.assertEqual(seen, [(0, 0), (1, 1), (2, 2)])
        self.assertEqual([r["verdict"] for r in report["items"]], ["SAFE", "ASK"])
        self.assertEqual((report["unlisted"], report["unmeasured"]), (30, 30))

    def test_frame_fits_the_screen_and_starts_with_free_space(self):
        item = {"bytes": hogs.GB, "verdict": "KEEP", "path": "/x", "note": "n"}
        report = {"free": 5 * hogs.GB, "total": 9 * hogs.GB, "data_used": 0, "nix_used": 0, "busy": [], "items": [item] * 50,
                  "nix_programs": []}
        frame = hogs.live_frame(report, 1, 2, ["/a"], False, os.terminal_size((80, 20)), hogs.GB)
        self.assertEqual(len(frame), 19)
        self.assertTrue(frame[0].startswith("5.0 GB free") and "1/2" in frame[1])
        self.assertTrue(all(any(line.startswith(v) for line in frame) for v in hogs.ORDER))


class Nix(unittest.TestCase):
    def programs(self, **installed):
        """Closure: system -> profile -> installed, plus system -> a service using `vm`."""
        def path(name):
            return f"/nix/store/{'0' * 32}-{name}"
        refs = {"system": ["profile", "service"], "profile": ["home-manager-path"], "home-manager-path": list(installed),
                "service": ["vm-1.0", "libc"], "vm-1.0": ["qemu"], "qemu": ["libc"], "libc": [], **installed}
        for needs in installed.values():
            refs |= {name: [] for name in needs if name not in refs}
        refs = {path(k): [path(v) for v in vs] for k, vs in refs.items()}
        rows = hogs.nix_programs([path("profile")], dict.fromkeys(refs, 10), refs)
        return {" ".join(row["programs"]): (row["bytes"], row["background"]) for row in rows}

    def test_own_shared_and_service_files(self):
        rows = self.programs(**{"oci-cli-3.9": ["sdk", "libc"], "cargo-1.9": ["llvm"], "rustc-wrapper-1.9": ["llvm"],
                                "vm-1.0": ["qemu"]})
        self.assertEqual(rows, {
            "oci-cli": (20, []),  # itself and its sdk; libc stays for the service
            "cargo": (10, []), "rustc": (10, []), "cargo rustc": (10, []),
            "vm": (20, ["vm"]),  # a service needs it too, and its qemu goes with it
        })

    def test_files_of_many_programs_belong_to_none(self):
        rows = self.programs(**{f"{n}-1": ["python"] for n in "abcde"})
        self.assertEqual(sum(size for size, _ in rows.values()), 50)

    def test_names(self):
        for path, name in {"oci-cli-3.96.3": "oci-cli", "python3.14-mitmproxy-12.3.1": "mitmproxy", "cherri-v2.4.0": "cherri",
                           "git-2.56.1-man": "git", "7zz-26.06": "7zz", "flighty-sync-env": "flighty-sync"}.items():
            self.assertEqual(hogs.program_name(f"/nix/store/{'a' * 32}-{path}"), name)

    def test_without_nix(self):
        with patch.object(hogs.shutil, "which", return_value=None):
            self.assertEqual(hogs.nix_report(), {"nix_current": 0, "nix_programs": []})


class Clean(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.rules = expanded(self.home, self.home + "/user")

    def put(self, name):
        path = Path(self.home, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        return path

    def item(self, name, verdict="ASK"):
        path = f"{self.home}/{name}"
        rule = hogs.classify(path, self.rules)
        return {"path": path, "bytes": 10**9, "verdict": verdict, "note": "",
                "command": list(rule.command), "idle": list(rule.idle), "fixed": "*" not in rule.path}

    def clean(self, items, verdict="ASK", pick=False, yes=False, answer="", ps="", opened=("/x",), jobs=()):
        # Every path handed to clean() must be in the fixture, never in the real home.
        for item in items:
            self.assertTrue(item["path"].startswith(self.home + "/"))
        with patch.object(hogs, "processes", return_value=ps), \
                patch.object(hogs, "open_paths", return_value=set(opened)), \
                patch.object(hogs, "job_paths", return_value=set(jobs)), \
                patch.object(hogs.sys.stdin, "isatty", return_value=True, create=True), \
                patch("builtins.input", return_value=answer), patch("builtins.print"):
            return hogs.clean({"items": items}, verdict, pick, yes, self.rules)

    def test_ask_deletes_all_ask_items_and_nothing_else(self):
        a, b, safe = self.put(".cache/a/f"), self.put(".local/state/b/f"), self.put(".cargo/registry/f")
        items = [self.item(".cache/a"), self.item(".local/state/b"), self.item(".cargo/registry", "SAFE")]
        self.assertEqual(self.clean(items, answer="y"), 0)
        self.assertFalse(a.parent.exists() or b.parent.exists())
        self.assertTrue(safe.exists())

    def test_anything_but_yes_deletes_nothing(self):
        a = self.put(".cache/a/f")
        for answer in ("", "n", "1"):
            self.clean([self.item(".cache/a")], answer=answer)
            self.assertTrue(a.exists())

    def test_nested_keep_and_job_paths_survive(self):
        keep = self.put(".local/state/app/outbox/queue.sqlite")
        old = self.put(".local/state/app/review/f")
        job = self.put(".local/state/app/job/log")
        self.clean([self.item(".local/state/app")], yes=True, jobs=[str(job.parent)])
        self.assertTrue(keep.exists() and job.exists())
        self.assertFalse(old.parent.exists())

    def test_pick_leaves_unchosen_children_of_a_chosen_folder(self):
        big, small = self.put(".local/state/scratch/big/f"), self.put(".local/state/scratch/small/f")
        items = [self.item(".local/state/scratch/big"), self.item(".local/state/scratch")]
        self.clean(items, pick=True, answer="2")
        self.assertTrue(big.exists())
        self.assertFalse(small.exists())
        self.clean(items, pick=True, answer="1 9")
        self.assertTrue(big.exists())

    def test_in_use_items_are_skipped(self):
        sid = "01a27360-30cc-7803-8b50-da82dd9e0b5a"
        opened, live = self.put(".cache/a/f"), self.put(f".local/state/scratch/{sid}/f")
        self.clean([self.item(".cache/a"), self.item(f".local/state/scratch/{sid}")],
                   yes=True, opened=[str(opened)], ps=f"codex resume {sid}")
        self.assertTrue(opened.exists() and live.exists())

    def test_shared_folder_loses_only_idle_children(self):
        sid = "01a27360-30cc-7803-8b50-da82dd9e0b5a"
        opened, live, idle = (self.put(f".local/state/scratch/{n}/f") for n in ("open", sid, "idle"))
        self.clean([self.item(".local/state/scratch")], yes=True, opened=[str(opened)], ps=f"codex resume {sid}")
        self.assertTrue(opened.exists() and live.exists())
        self.assertFalse(idle.exists())

    def test_broad_job_path_does_not_block_and_exact_one_does(self):
        a = self.put(".cache/a/f")
        self.clean([self.item(".cache/a")], yes=True, jobs=[self.item(".cache/a")["path"]])
        self.assertTrue(a.exists())
        self.clean([self.item(".cache/a")], yes=True, jobs=[self.home + "/.cache"])
        self.assertFalse(a.exists())

    def test_backup_cache_waits_for_the_backup(self):
        cache = self.put(".local/state/backup/cache/f")
        item = self.item(".local/state/backup/cache", "SAFE")
        self.clean([item], "SAFE", yes=True, ps="/x/bin/backup-tool run")
        self.assertTrue(cache.exists())
        self.clean([item], "SAFE", yes=True)
        self.assertFalse(cache.exists())
        self.assertTrue(cache.parent.exists())

    def test_symlinks_are_removed_not_followed(self):
        outside = self.put("precious/f")
        self.put(".cache/a/f")
        os.symlink(outside.parent, f"{self.home}/.cache/a/link")
        # A protected neighbor forces the item-by-item path, which must not follow links either.
        self.clean([self.item(".cache/a")], yes=True, jobs=[f"{self.home}/.cache/a/f", f"{outside.parent}x"])
        self.assertTrue(outside.exists())
        self.assertFalse(os.path.lexists(f"{self.home}/.cache/a/link"))
        os.symlink(outside.parent, f"{self.home}/.cache/a/link")
        self.clean([self.item(".cache/a")], yes=True)
        self.assertTrue(outside.exists())

    def test_job_paths_include_shell_commands(self):
        with open(f"{self.home}/j.plist", "wb") as handle:
            plistlib.dump({"ProgramArguments": ["/bin/sh", "-c", "cd /a/b && run"], "StandardOutPath": "/c d/log"}, handle)
        self.assertLessEqual({"/a/b", "/c d/log"}, hogs.job_paths(self.home))


if __name__ == "__main__":
    unittest.main()
