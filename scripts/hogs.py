"""Show what fills this Mac's disk and whether each item looks removable.

The report never deletes. `hogs clean` deletes the SAFE section, `hogs clean ask`
the ASK section, `hogs clean --pick` chosen ASK items, each after one question.
Verdicts come from the path alone, so cleaning first skips whatever is in use and
flags recent or uncommitted work. Your own folders are described by rules in
~/.config/hogs/config.toml. Sizes are allocated decimal GB; APFS
clones are counted in full, so freeing an item can return less than its size.
"""

import argparse
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePath
from typing import NamedTuple

VERSION = "0.3.0"
GB = 10**9
HOME = str(Path.home())
# The per-user /var/folders/xx/yyy directory; _CS_DARWIN_USER_DIR is its 0/ child.
USER_DIR = os.path.dirname(os.path.realpath(os.confstr(65536))) if sys.platform == "darwin" else "/nonexistent"
DATA = "/System/Volumes/Data"
ORDER = ["SAFE", "ASK", "LOOK", "KEEP"]
COLORS = {"SAFE": 32, "ASK": 33, "LOOK": 36, "KEEP": 90}

class Rule(NamedTuple):
    verdict: str
    path: str
    note: str
    command: tuple = ()  # clean through the owning tool instead of deleting files
    idle: tuple = ()  # skip while any of these programs runs; open files alone would not show it


# First match wins, and config rules come before these. `*` matches exactly one
# path component. A rule nested inside another rule's directory is reported on
# its own and subtracted from the parent.
RULES = [
    Rule("SAFE", "~/.cache/uv", "uv downloads: uv cache prune",
         command=("uv", "cache", "prune"), idle=("uv",)),
    Rule("SAFE", "~/.cache/.bun", "Bun downloads: bun pm cache rm",
         command=("bun", "pm", "cache", "rm"), idle=("bun",)),
    Rule("SAFE", "~/.bun/install/cache", "Bun downloads: bun pm cache rm",
         command=("bun", "pm", "cache", "rm"), idle=("bun",)),
    Rule("SAFE", "~/.npm", "npm downloads: npm cache clean --force",
         command=("npm", "cache", "clean", "--force"), idle=("npm",)),
    Rule("SAFE", "~/.cargo/registry", "Rust downloads, fetched again on demand",
         idle=("cargo",)),
    Rule("SAFE", "~/.cache/nix", "Nix evaluation and download cache",
         idle=("darwin-rebuild", "nix", "nix-build", "nix-store")),
    Rule("SAFE", "~/Library/Caches/Homebrew", "brew cleanup -s",
         command=("brew", "cleanup", "-s"), idle=("brew",)),
    Rule("SAFE", "~/Library/Developer/Xcode/DerivedData", "Xcode build output, if no build is running",
         idle=("Xcode", "xcodebuild")),
    Rule("SAFE", "~/Library/Developer/Xcode/*DeviceSupport", "device symbols, copied again on next connect"),
    Rule("SAFE", "{user}/X/*.code_sign_clone", "browser launch copies; usually APFS clones that free little",
         idle=("Google Chrome",)),
    Rule("ASK", "~/.Trash", "Trash: empty it if nothing needs restoring"),
    Rule("ASK", "~/Library/Mobile Documents/.Trash", "iCloud Trash: empty it if nothing needs restoring"),
    Rule("ASK", "~/Downloads", "old downloads"),
    Rule("ASK", "~/.cache/*", "rebuildable by convention; check the owning tool first"),
    Rule("ASK", "~/Library/Caches/*", "app cache; quit the app first"),
    Rule("ASK", "{user}/T/*", "temp files; leftovers if no process has them open"),
    Rule("ASK", "{user}/C/*", "app cache; quit the app first"),
    Rule("ASK", "/private/tmp/*", "temp files; may belong to a running agent"),
    Rule("ASK", "/private/var/tmp/*", "temp files, test logs"),
    Rule("ASK", "~/Library/Developer/CoreSimulator", "simulators: xcrun simctl delete unavailable",
         command=("xcrun", "simctl", "delete", "unavailable"), idle=("Xcode", "xcodebuild")),
    Rule("ASK", "/Library/Developer/CoreSimulator", "simulator runtimes: xcrun simctl runtime list"),
    Rule("KEEP", "~/Library/Developer/Xcode/Archives", "release archives with crash symbols"),
    Rule("KEEP", "~/Library/Application Support/MobileSync", "iPhone backups"),
    Rule("KEEP", "~/.local/state/*", "app state"),
    Rule("KEEP", "~/.local/share/*", "app data"),
    Rule("KEEP", "~/.colima", "Linux VM disk for containers: docker system df"),
    Rule("KEEP", "~/.codex", "Codex sessions and state"),
    Rule("KEEP", "~/.claude", "Claude sessions and state"),
    Rule("KEEP", "~/Pictures/Photos Library.photoslibrary", "Photos, its previews and search index; managed by Photos"),
    Rule("KEEP", "~/Library/Messages", "message history and attachments"),
    Rule("KEEP", "~/Library/Group Containers/*", "app data"),
    Rule("KEEP", "~/Library/Containers/*", "app data"),
    Rule("KEEP", "~/Library/Daemon Containers", "macOS service data"),
    Rule("KEEP", "~/Library/Metadata", "Spotlight index"),
    Rule("KEEP", "~/Library/Application Support/*", "app data"),
    Rule("KEEP", "~/Desktop", "personal files (iCloud)"),
    Rule("KEEP", "~/Documents", "personal files (iCloud)"),
    Rule("KEEP", "/Applications/*", "installed app"),
    Rule("KEEP", "/Library/Developer/CommandLineTools", "Apple developer tools"),
    Rule("KEEP", "/opt/homebrew", "Homebrew packages: brew list"),
    Rule("KEEP", "/private/var/db", "macOS logs and databases, rotated by macOS"),
    Rule("KEEP", DATA + "/System", "macOS downloaded assets"),
]

# Work that makes a cleanup unsafe or misleading, by executable or argument.
BUSY = {
    "nix-store", "nix-collect-garbage", "nix-build", "darwin-rebuild", "xcodebuild",
    "restic", "brew", "cargo",
}
# These also run long-lived apps, so only their package commands count.
PACKAGE_MANAGERS = {"uv", "bun", "npm"}
PACKAGE_COMMANDS = {"install", "add", "sync", "ci", "cache", "update"}


def expand(rule, home=HOME, user=USER_DIR):
    path = home + rule.path[1:] if rule.path == "~" or rule.path.startswith("~/") else rule.path
    return rule._replace(path=path.replace("{user}", user))


def matches(path, pattern):
    # An absolute pattern matches component by component over the whole path.
    return len(PurePath(pattern).parts) == len(PurePath(path).parts) and PurePath(path).match(pattern)


def load_rules(config=None, home=HOME, user=USER_DIR):
    """Config rules, then the built-in ones. A bad config stops everything: a
    skipped KEEP rule could get its folder deleted."""
    path = config or os.environ.get("HOGS_CONFIG") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or home + "/.config", "hogs", "config.toml")
    own = []
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
        if set(data) - {"rules"} or not isinstance(data.get("rules", []), list):
            raise ValueError("expected only [[rules]]")
        own = [parse_rule(entry, home) for entry in data.get("rules", [])]
    except FileNotFoundError:
        if config or os.environ.get("HOGS_CONFIG"):
            raise SystemExit(f"hogs: no config at {path}") from None
    except (OSError, ValueError) as error:
        raise SystemExit(f"hogs: {path}: {error}") from None
    return [expand(rule, home, user) for rule in own + RULES]


def parse_rule(entry, home):
    if not isinstance(entry, dict) or not {"verdict", "path", "note"} <= set(entry) <= set(Rule._fields):
        raise ValueError(f"a rule needs verdict, path and note, and may have command and idle: {entry}")
    lists = {key: entry.get(key, []) for key in ("command", "idle")}
    if any(not isinstance(v, list) or any(not isinstance(x, str) for x in v) for v in lists.values()):
        raise ValueError(f"command and idle must be lists of strings: {entry}")
    if any(not isinstance(entry[key], str) for key in ("verdict", "path", "note")):
        raise ValueError(f"verdict, path and note must be strings: {entry}")
    if entry["verdict"] not in ("SAFE", "ASK", "KEEP"):
        raise ValueError(f"verdict must be SAFE, ASK or KEEP: {entry}")
    rule = Rule(entry["verdict"], entry["path"].rstrip("/"), entry["note"], *map(tuple, lists.values()))
    path = expand(rule, home).path
    if not path.startswith("/") or ".." in PurePath(path).parts or "**" in path:
        raise ValueError(f"path must start with / or ~/ and not contain .. or **: {entry}")
    if rule.verdict != "KEEP" and any(matches(str(p), path) for p in [Path(home), *Path(home).parents]):
        raise ValueError(f"this would offer your whole home folder for deletion: {entry}")
    return rule


def classify(path, rules):
    return next((rule for rule in rules if matches(path, rule.path)), None)


def parse_du(text):
    sizes = {}
    for line in text.splitlines():
        kib, tab, path = line.partition("\t")
        if tab and kib.strip().isdigit():
            sizes[path] = int(kib) * 1024
    return sizes


def attribute(root, sizes, children, rules, minimum, covered=False):
    """Non-overlapping rows for root: each byte is reported in at most one row."""
    # Cleanup candidates are worth listing at a fifth of the normal size.
    if sizes[root] < minimum / 5:
        return []
    rule = classify(root, rules)
    rows = []
    for child in children.get(root, ()):
        rows += attribute(child, sizes, children, rules, minimum, covered or bool(rule))
    rest = sizes[root] - sum(row["bytes"] for row in rows)
    covering = rule or Rule("LOOK", root, "many smaller items; du -hd1 to look inside")
    floor = minimum * {"SAFE": 0.2, "KEEP": 2}.get(covering.verdict, 1)
    if (rule or not covered) and rest >= floor:
        rows.append({
            "bytes": rest, "verdict": covering.verdict, "path": root, "note": covering.note,
            "command": list(covering.command), "idle": list(covering.idle),
            # A rule naming one fixed folder (Trash, DerivedData) empties it; its owner expects it to exist.
            "fixed": "*" not in covering.path,
        })
    return rows


def targets():
    """Directories to measure, split so the large ones run in parallel."""
    found = []
    for base in (HOME, HOME + "/Library"):
        for entry in os.scandir(base):
            if entry.is_dir(follow_symlinks=False) and entry.path != HOME + "/Library":
                found.append(entry.path)
    system = [
        "/Applications", "/Library", "/opt", "/Users/Shared", "/private/tmp",
        "/private/var/tmp", "/private/var/db", DATA + "/System", USER_DIR,
    ]
    return found + [p for p in system if os.path.isdir(p)]


def measure(path, timeout):
    """Return (sizes, finished). Unreadable folders are skipped by du."""
    try:
        done = subprocess.run(["/usr/bin/du", "-xk", "-d", "6", path],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              errors="surrogateescape", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {}, False
    return parse_du(done.stdout), True


def busy(ps_output, watched=frozenset()):
    names = set()
    for line in ps_output.splitlines():
        words = [os.path.basename(w) for w in line.split()[:3]]
        names.update((BUSY | watched).intersection(words))
        if words[:1] and words[0] in PACKAGE_MANAGERS and PACKAGE_COMMANDS.intersection(words[1:]):
            names.add(words[0])
        if words[:1] == ["nix"] and {"build", "store", "flake"}.intersection(words):
            names.add("nix")
    return sorted(names)


def disk():
    df = subprocess.run(["/bin/df", "-k", DATA, "/nix"], capture_output=True, text=True).stdout
    volumes = {f[-1]: f for f in (line.split() for line in df.splitlines()[1:])}
    data = volumes[DATA]
    return {
        "free": int(data[3]) * 1024,
        "total": int(data[1]) * 1024,
        "data_used": int(data[2]) * 1024,
        "nix_used": int(volumes["/nix"][2]) * 1024 if "/nix" in volumes else 0,
    }


def nix_closure():
    """(profiles, sizes, references) of everything the installed system and user profiles need."""
    links = ["/run/current-system/sw", f"/etc/profiles/per-user/{os.path.basename(HOME)}", HOME + "/.nix-profile"]
    profiles = [p for p in map(os.path.realpath, links) if p.startswith("/nix/store/") and os.path.exists(p)]
    system = os.path.realpath("/run/current-system")
    roots = [p for p in [system, *profiles] if os.path.exists(p)]
    if not roots or not shutil.which("nix"):
        return [], {}, {}
    ask = ["nix", "--extra-experimental-features", "nix-command", "path-info", "--recursive", "--json"]
    for version in (["--json-format", "1"], []):  # older Nix has one format and no such option
        done = subprocess.run(ask + version + roots, capture_output=True, text=True)
        if done.returncode == 0:
            break
    else:
        return [], {}, {}
    info = json.loads(done.stdout)
    if isinstance(info, list):
        info = {entry["path"]: entry for entry in info}
    return (profiles, {p: entry["narSize"] for p, entry in info.items()},
            {p: [r for r in entry["references"] if r != p] for p, entry in info.items()})


def program_name(path):
    name = re.sub(r"^[0-9a-z]{32}-", "", os.path.basename(path))
    name = re.sub(r"^(python3|perl5)\.[\d.]+-", "", name)
    name = re.sub(r"-(man|info|doc|bin|lib|dev)$", "", name)
    return re.sub(r"-(wrapper|env)$", "", re.sub(r"(-wrapper)?-v?\d[\w.+-]*$", "", name))


def nix_programs(profiles, sizes, references):
    """Installed programs by the space that returns when they go.

    Files several programs need are a row of their own naming all of them. Files
    that anything else needs, or more than four programs, belong to nobody.
    """
    profiles, waiting = set(), list(profiles)
    while waiting:
        profile = waiting.pop()
        profiles.add(profile)
        waiting += [r for r in references.get(profile, ()) if r.endswith("-home-manager-path")]
    programs = {}
    for profile in profiles:
        for path in references.get(profile, ()):
            if path not in profiles:
                programs.setdefault(program_name(path), set()).add(path)
    installed = set().union(*programs.values())

    def needed(start, stop):
        seen, stack = set(), list(start)
        while stack:
            path = stack.pop()
            if path not in seen:
                seen.add(path)
                if path not in stop:
                    stack += references.get(path, ())
        return seen

    used = {r for refs in references.values() for r in refs}
    # Walk from the top without entering a program: what is reached is not any program's own.
    other = needed(set(references) - used, profiles | installed)
    owners = {}
    for name, paths in programs.items():
        for path in needed(paths, profiles) - (other - installed):
            owners.setdefault(path, set()).add(name)
    rows = {}
    for path, names in owners.items():
        if len(names) <= 4:
            row = rows.setdefault(frozenset(names), {"bytes": 0, "programs": sorted(names), "background": sorted(
                name for name in names if programs[name] & other)})
            row["bytes"] += sizes[path]
    return sorted(rows.values(), key=lambda row: (-row["bytes"], row["programs"]))


def nix_report():
    profiles, sizes, references = nix_closure()
    return {"nix_current": sum(sizes.values()), "nix_programs": nix_programs(profiles, sizes, references)}


def collect(minimum, timeout, rules, show):
    """Measure everything; show(report, done, count, left) runs at the start and after each folder."""
    report = disk() | {
        "nix_current": 0, "nix_programs": [], "unlisted": 0, "unmeasured": 0,
        "busy": busy(processes(), own_programs(rules)), "unfinished": [], "items": [],
    }
    left, measured = targets(), 0
    count = len(left)
    show(report, 0, count, left)
    with ThreadPoolExecutor(8) as pool:
        nix = pool.submit(nix_report) if report["nix_used"] else None
        waiting = {pool.submit(measure, root, timeout): root for root in left}
        try:
            for future in as_completed(waiting):
                root, (sizes, finished) = waiting[future], future.result()
                left.remove(root)
                if not finished:
                    report["unfinished"].append(root)
                if root in sizes:
                    measured += sizes[root]
                    children = {}
                    for path in sizes:
                        children.setdefault(os.path.dirname(path), []).append(path)
                    report["items"] += attribute(root, sizes, children, rules, minimum)
                    report["items"].sort(key=lambda r: (ORDER.index(r["verdict"]), -r["bytes"], r["path"]))
                report["unlisted"] = max(0, report["data_used"] - sum(r["bytes"] for r in report["items"]))
                report["unmeasured"] = max(0, report["data_used"] - measured)
                if nix and nix.done():
                    report |= nix.result()
                show(report, count - len(left), count, left)
        except KeyboardInterrupt:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        if nix:
            report |= nix.result()
    return report


def processes():
    return subprocess.run(["/bin/ps", "-axwwo", "command="], capture_output=True,
                          text=True, errors="replace").stdout


def progress_line(done, count, left):
    filled = 20 * done // count
    # Folders start in order, so the first unfinished one is being measured now.
    return f"Measuring [{'#' * filled}{'.' * (20 - filled)}] {done}/{count}  {left[0].replace(HOME, '~', 1)}"


def show_line(report, done, count, left):
    """One live line on stderr, so pipes and --json stay clean."""
    if not sys.stderr.isatty():
        return
    line = f"{report['free'] / GB:.1f} GB free  {progress_line(done, count, left)}" if left else ""
    print(f"\r\033[K{line[:shutil.get_terminal_size().columns - 1]}", end="", file=sys.stderr, flush=True)


def live_frame(report, done, count, left, color, size, minimum):
    """The report so far, cut to the screen. KEEP comes last, so it is what gets cut."""
    lines = render(report, color, size.columns, minimum, done=False).splitlines()
    lines[1:1] = [progress_line(done, count, left)[:size.columns]]
    return lines[:size.lines - 1]


def show_sections(color, minimum):
    def show(report, done, count, left):
        if left:
            frame = live_frame(report, done, count, left, color, shutil.get_terminal_size(), minimum)
            # Home, then clear each line's tail and everything below: no flicker.
            print("\033[H" + "".join(line + "\033[K\n" for line in frame) + "\033[J", end="", flush=True)
    return show


def own_programs(rules):
    """Programs named by rules, minus those whose mere presence means nothing."""
    return {name for rule in rules for name in rule.idle} - PACKAGE_MANAGERS - {"nix"}


def running(ps_output, rules):
    names = set(busy(ps_output, own_programs(rules)))
    for app in ("Google Chrome", "Xcode"):
        if f"/{app}.app/Contents/MacOS/{app}" in ps_output:
            names.add(app)
    return names


def open_paths():
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-w", "-Fn"], capture_output=True,
                            text=True, errors="surrogateescape", timeout=120)
    paths = {line[1:] for line in result.stdout.splitlines() if line.startswith("n/")}
    if not paths:
        raise SystemExit("hogs: lsof returned nothing, so open files are unknown. Nothing deleted.")
    return paths


def job_paths(directory=HOME + "/Library/LaunchAgents"):
    """Paths that scheduled jobs use; they are idle between runs, not abandoned."""
    def strings(value):
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            return [s for item in value for s in strings(item)]
        return [value] if isinstance(value, str) else []

    found = set()
    for name in glob.glob(directory + "/*.plist"):
        with open(name, "rb") as handle:
            for text in strings(plistlib.load(handle)):
                found.add(text)
                found.update(re.findall(r"/[^\s\"';:]+", text))
    return {path.rstrip("/") for path in found if path.startswith("/")}


def inside(path, parent):
    return path == parent or path.startswith(parent + "/")


def in_use(path, ps_output, opened):
    # Agent folders are named by session ID, which a live session has in its command.
    name = os.path.basename(path)
    if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", name) and name in ps_output:
        return "its agent session is running"
    if any(inside(entry, path) for entry in opened):
        return "has open files"
    return None


def busy_children(item, ps_output, opened):
    """A fixed folder (Trash, Downloads) holds unrelated things, so judge each alone."""
    if item["command"] or not item["fixed"]:
        return set()
    try:
        children = [os.path.join(item["path"], name) for name in os.listdir(item["path"])]
    except OSError:
        return set()  # deleting reports the same error
    return {child for child in children if in_use(child, ps_output, opened)}


def skip_reason(item, ps_output, names, opened, jobs):
    active = set(item["idle"]) & names
    if active:
        return "in use by " + ", ".join(sorted(active))
    if item["command"]:
        tool = item["command"][0]
        return None if shutil.which(tool) else f"{tool} is not installed"
    if item["path"] in jobs:
        return "used by a scheduled job"
    if item["fixed"]:
        return None
    return in_use(item["path"], ps_output, opened)


def warnings(path):
    found = []
    recent = subprocess.run(["/usr/bin/find", path, "-type", "f", "-mtime", "-2", "-print", "-quit"],
                            capture_output=True).stdout
    if recent:
        found.append("changed in the last 2 days")
    repos = subprocess.run(["/usr/bin/find", path, "-maxdepth", "4", "-name", ".git", "-prune", "-print"],
                           capture_output=True, text=True, errors="surrogateescape").stdout.splitlines()
    for repo in map(os.path.dirname, repos):
        git = ["git", "-C", repo]
        dirty = subprocess.run(git + ["status", "--porcelain"], capture_output=True)
        unpushed = subprocess.run(git + ["log", "-1", "--format=%h", "HEAD", "--branches", "--not", "--remotes"],
                                  capture_output=True)
        if dirty.returncode or dirty.stdout or unpushed.returncode or unpushed.stdout:
            found.append("has uncommitted or unpushed code")
            break
    return found


def protected_paths(verdict, rules, unchosen, jobs):
    """Everything a chosen folder may contain that this cleanup must leave."""
    ruled = {path for rule in rules for path in glob.glob(rule.path, include_hidden=True)}
    return {p for p in ruled if classify(p, rules).verdict != verdict} | set(unchosen) | set(jobs)


def delete(path, protected, errors):
    """Remove path except protected descendants. Never follows symlinks."""
    if any(inside(path, keep) for keep in protected):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        if any(inside(keep, path) for keep in protected):
            delete_contents(path, protected, errors)
        else:
            shutil.rmtree(path, onexc=lambda _f, name, error: errors.append(f"{name}: {error.strerror or error}"))
        return
    try:
        os.unlink(path)
    except OSError as error:
        errors.append(f"{path}: {error.strerror}")


def delete_contents(path, protected, errors):
    try:
        names = os.listdir(path)
    except OSError as error:
        errors.append(f"{path}: {error.strerror}")
        return
    for name in names:
        delete(os.path.join(path, name), protected, errors)


def clean_item(item, protected):
    errors = []
    # A protected parent (KEEP around a SAFE cache) says nothing about this item.
    protected = {p for p in protected if inside(p, item["path"])}
    command = item["command"]
    if command:
        done = subprocess.run(command, capture_output=True, text=True, errors="replace")
        if done.returncode:
            errors.append((done.stderr or done.stdout).strip()[-300:] or f"{command[0]} failed")
    elif item["fixed"]:
        delete_contents(item["path"], protected, errors)
    else:
        delete(item["path"], protected, errors)
    return errors


def parse_pick(text, count):
    numbers = [int(n) for n in re.split(r"[\s,]+", text.strip()) if n]
    if any(not 1 <= n <= count for n in numbers):
        raise ValueError(text)
    return sorted(set(numbers))


def free_bytes():
    stat = os.statvfs(HOME)
    return stat.f_bavail * stat.f_frsize


def clean(report, verdict, pick, yes, rules):
    items = [row for row in report["items"] if row["verdict"] == verdict]
    listed = {row["path"] for row in items}
    ps_output = processes()
    names, opened, jobs = running(ps_output, rules), open_paths(), job_paths()
    ready = []
    for item in items:
        reason = skip_reason(item, ps_output, names, opened, jobs)
        label = f"{item['bytes'] / GB:6.1f}  {item['path'].replace(HOME, '~', 1)}"
        if reason:
            print(f"  -  {label}\n             skipped: {reason}")
            continue
        ready.append(item)
        print(f"{len(ready):>3}  {label}")
        kept = len(busy_children(item, ps_output, opened))
        if kept:
            print(f"             keeps {kept} in use")
        notes = warnings(item["path"]) if verdict == "ASK" else []
        if notes:
            print("             WARNING: " + "; ".join(notes))
    if not ready:
        print("Nothing to clean.")
        return 0
    if not (yes or sys.stdin.isatty()):
        print("Nothing deleted. Run in a terminal, or add --yes.")
        return 1
    try:
        if pick:
            chosen = parse_pick(input("\nNumbers to delete for good (Enter cancels): "), len(ready))
            ready = [ready[n - 1] for n in chosen]
        elif not yes:
            total = sum(row["bytes"] for row in ready) / GB
            if input(f"\nDelete these {len(ready)} for good, about {total:.1f} GB? [y/N] ").strip().lower() not in ("y", "yes"):
                ready = []
    except ValueError:
        print("Not a number from the list. Nothing deleted.")
        return 1
    except (EOFError, KeyboardInterrupt):
        print()
        ready = []
    if not ready:
        print("Nothing deleted.")
        return 0

    chosen_paths = {row["path"] for row in ready}
    protected = protected_paths(verdict, rules, listed - chosen_paths, jobs)
    before, failed = free_bytes(), False
    for item in ready:
        # The question may have waited a long time, so look again right before deleting.
        ps_output, opened = processes(), open_paths()
        reason = skip_reason(item, ps_output, running(ps_output, rules), opened, jobs)
        errors = [] if reason else clean_item(item, protected | busy_children(item, ps_output, opened))
        short = item["path"].replace(HOME, "~", 1)
        print(f"skipped  {short}: {reason}" if reason else f"{'PARTIAL' if errors else 'cleaned'}  {short}")
        for error in errors[:3]:
            print(f"         {error}")
        failed = failed or bool(errors)
    after = free_bytes()
    print(f"\n{after / GB:.1f} GB free ({(after - before) / GB:+.1f})")
    return int(failed)


def render(report, color, width, minimum, done=True):
    def gb(n):
        return f"{n / GB:6.1f}"

    def short(path):
        path = path.replace(USER_DIR, "$TMPDIR/..").replace(HOME, "~", 1)
        return path if len(path) <= 52 else path[:24] + "..." + path[-25:]

    out = [f"{report['free'] / GB:.1f} GB free of {report['total'] / GB:.0f}   "
           f"(files {report['data_used'] / GB:.0f}, "
           + (f"Nix {report['nix_used'] / GB:.0f}, " if report["nix_used"] else "") + "rest macOS)"]
    if report["busy"]:
        out.append("Running now, so leave their files alone: " + ", ".join(report["busy"]))
    heads = {"SAFE": "comes back by itself", "ASK": "probably removable, check first",
             "LOOK": "mixed folders with no rule", "KEEP": "leave alone"}
    for verdict in ORDER:
        rows = [r for r in report["items"] if r["verdict"] == verdict]
        if done and not rows:
            continue
        head = f"{verdict}  {heads[verdict]}, {sum(r['bytes'] for r in rows) / GB:.1f} GB"
        out += ["", f"\033[1;{COLORS[verdict]}m{head}\033[0m" if color else head]
        for r in rows:
            line = f"{gb(r['bytes'])}  {short(r['path']):<52}  {r['note']}"
            out.append(line[:width].rstrip() if width else line.rstrip())
    # `clean` cannot remove programs, so they follow the same size floor as SAFE items.
    rows = [r for r in report["nix_programs"] if r["bytes"] >= minimum / 5]
    if rows:
        head = "NIX   programs you installed; to uninstall one, remove it from your Nix config"
        out += ["", f"\033[1;35m{head}\033[0m" if color else head]
        for r in rows:
            notes = ["shared, returns when all of them go"] if len(r["programs"]) > 1 else []
            if r["background"]:
                notes.append("also used by " + ("a service or another package" if len(r["programs"]) == 1
                                                else "a service or another package: " + ", ".join(r["background"])))
            line = f"{gb(r['bytes'])}  {' + '.join(r['programs']):<52}  {'; '.join(notes)}"
            out.append(line[:width].rstrip() if width else line.rstrip())
    if not done:
        return "\n".join(out)
    out.append("")
    if report["nix_used"]:
        out.append(f"{gb(report['nix_used'])}  /nix: {report['nix_current'] / GB:.1f} GB is the installed system; the rest is "
                   "old builds, often held by forgotten links (nix-store --gc --print-roots)")
    out.append(f"{gb(report['unlisted'])}  not listed: small items, plus {report['unmeasured'] / GB:.1f} GB this user cannot read"
               + (" or that timed out" if report["unfinished"] else ""))
    out += [f"Timed out, not counted: {p}" for p in report["unfinished"]]
    return "\n".join(out)


EPILOG = """examples:
  hogs                  report what fills the disk
  hogs --json           the same for scripts: full paths, sizes in bytes
  hogs clean            list the SAFE items, ask once, delete them
  hogs clean ask        the same for the ASK section
  hogs clean --pick     choose ASK items by number

Deleting is permanent. Without a terminal, clean only lists unless --yes is given.
exit codes: 0 done, 1 not (fully) done, 2 wrong usage"""


def main():
    ap = argparse.ArgumentParser(
        prog="hogs", description=__doc__, epilog=EPILOG, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"hogs {VERSION}")
    ap.add_argument("action", nargs="?", choices=["clean"], help="delete a section instead of only reporting")
    ap.add_argument("section", nargs="?", choices=["safe", "ask"], help="section to clean (default safe)")
    ap.add_argument("--pick", action="store_true", help="clean: choose ASK items by number")
    ap.add_argument("--yes", action="store_true", help="clean: do not ask")
    ap.add_argument("--min", type=float, default=0.5, metavar="GB", help="smallest item to list (default 0.5; a fifth of that for SAFE, double for KEEP)")
    ap.add_argument("--timeout", type=float, default=90, metavar="S", help="limit per folder, for stalled iCloud reads (default 90)")
    ap.add_argument("--config", metavar="FILE", help="rules file (default ~/.config/hogs/config.toml, or $HOGS_CONFIG)")
    ap.add_argument("--json", action="store_true", help="full paths and bytes, for agents")
    args = ap.parse_args()
    if not args.action and (args.pick or args.yes):
        ap.error("--pick and --yes go with clean")
    if args.pick and (args.yes or args.section == "safe"):
        ap.error("--pick chooses ASK items and always asks")
    if args.action and args.json:
        ap.error("--json is for the report")
    rules = load_rules(args.config)
    tty = sys.stdout.isatty()
    color = tty and not os.environ.get("NO_COLOR")
    live = tty and not args.action and not args.json
    if live:
        # The alternate screen keeps the half-finished report out of the scrollback.
        print("\033[?1049h\033[?25l", end="", flush=True)
    try:
        report = collect(args.min * GB, args.timeout, rules, show_sections(color, args.min * GB) if live else show_line)
    finally:
        if live:
            print("\033[?25h\033[?1049l", end="", flush=True)
    if args.action:
        sys.exit(clean(report, "ASK" if args.pick or args.section == "ask" else "SAFE", args.pick, args.yes, rules))
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(render(report, color, shutil.get_terminal_size().columns if tty else 0, args.min * GB))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nhogs: stopped")
