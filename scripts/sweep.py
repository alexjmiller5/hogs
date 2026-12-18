"""Sweep stale Chrome clones and Xcode DerivedData, with conservative open-file checks.

Chrome clones default to 12 idle hours; DerivedData defaults to 14
idle days. A single bounded lsof inventory protects both roots. Unknown
inventory state never authorizes removal. Candidate-root .keep/.pending
markers and explicit --protect-path paths retain artifacts. The working free
space target is diagnostic only; it never widens cleanup scope.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

DAY = 86400


def emit(event, **fields):
    print(json.dumps({"event": event, "at": time.time(), **fields}, sort_keys=True), flush=True)


def command(args, timeout):
    """Bound the whole command group, including children holding output pipes."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, errors="surrogateescape", start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=1)
        raise RuntimeError(f"{args[0]} timed out after {timeout:g}s") from None
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def stale(path, cutoff):
    """True when nothing under path (symlinks not followed) changed after cutoff."""
    if path.is_symlink() or path.lstat().st_mtime > cutoff:
        return False

    def unreadable(error):
        raise error

    for dirpath, dirnames, filenames in os.walk(path, onerror=unreadable, followlinks=False):
        for name in dirnames + filenames:
            # Disappearing entries are uncertainty, not proof of idleness.
            if os.lstat(os.path.join(dirpath, name)).st_mtime > cutoff:
                return False
    return True


def open_files(timeout):
    result = command(["lsof", "-nP", "-F0n"], timeout)
    if result.stderr.strip() or result.returncode not in (0, 1):
        raise RuntimeError(f"lsof inventory failed (exit {result.returncode}): {result.stderr.strip()[:2000]}")
    if result.returncode == 1 and not result.stdout.strip():
        return set()
    if result.returncode != 0 or "\0" not in result.stdout:
        raise RuntimeError("lsof returned an incomplete or malformed field inventory")
    fields = result.stdout.split("\0")
    if fields.pop() not in ("", "\n"):
        raise RuntimeError("lsof returned an unterminated field inventory")
    paths = set()
    have_process = False
    for field in fields:
        field = field.removeprefix("\n")
        if field.startswith("p") and field[1:].isascii() and field[1:].isdigit():
            have_process = True
        elif not have_process or not field or field[0] not in ("f", "n") or field == "f":
            raise RuntimeError("lsof returned malformed or unexpected fields")
        # macOS emits a bare n for descriptors without a name. It is a valid
        # framed record, but contributes no filesystem path to the inventory.
        if field.startswith("n/"):
            name = field[1:].removesuffix(" (deleted)")
            paths.add(Path(name).resolve())
    if not paths:
        raise RuntimeError("lsof returned no usable absolute file names")
    return paths


def protected(path, retained):
    canonical = path.resolve()
    if any(canonical == p or canonical in p.parents or p in canonical.parents for p in retained):
        return "protected_path"
    if any(os.path.lexists(path / marker) for marker in (".keep", ".pending")):
        return "retention_marker"
    return None


def positive(value):
    parsed = float(value)
    if not 0 < parsed < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return parsed


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--chrome-hours", type=positive, default=12)
    ap.add_argument("--derived-data-days", type=positive, default=14)
    ap.add_argument("--command-timeout", type=positive, default=30, help="seconds per external command")
    ap.add_argument("--working-target-gib", type=positive, default=25, help="reporting target, never a cleanup trigger")
    ap.add_argument("--protect-path", action="append", type=Path, default=[])
    ap.add_argument("--chrome-only", action="store_true")
    ap.add_argument("--prune-uv-cache", action="store_true", help="also run supported uv cache prune (no --force)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    home = Path.home()
    before = shutil.disk_usage(home).free
    counts = {"candidates": 0, "skipped": 0, "errors": 0, "removed": 0, "would_remove": 0}
    roots = []
    selected = []
    retained = [p.expanduser().resolve() for p in args.protect_path]
    emit("start", free_before_bytes=before, working_target_gib=args.working_target_gib, dry_run=args.dry_run)

    def error(stage, message, path=None):
        counts["errors"] += 1
        emit("error", stage=stage, error=str(message), **({"path": str(path)} if path else {}))

    try:
        temp = command(["getconf", "DARWIN_USER_TEMP_DIR"], args.command_timeout)
        if temp.returncode != 0 or temp.stderr.strip() or not Path(temp.stdout.strip()).is_absolute():
            raise RuntimeError(f"getconf failed (exit {temp.returncode}): {temp.stderr.strip()[:2000]}")
        roots.append(("chrome", Path(temp.stdout.strip()).parent / "X/com.google.Chrome.code_sign_clone", args.chrome_hours * 3600))
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        error("getconf", exc)
    if not args.chrome_only:
        roots.append(("derived_data", home / "Library/Developer/Xcode/DerivedData", args.derived_data_days * DAY))

    for category, root, max_age in roots:
        emit("root", category=category, path=str(root), minimum_idle_seconds=max_age)
        if root.is_symlink():
            counts["skipped"] += 1
            emit("skipped", path=str(root), reason="symlink_root")
            continue
        if not root.exists():
            emit("root_absent", category=category, path=str(root))
            continue
        try:
            root_identity = (root.stat().st_dev, root.stat().st_ino)
            entries = sorted(root.iterdir())
        except OSError as exc:
            error("enumeration", exc, root)
            continue
        for path in entries:
            reason = None
            try:
                if path.is_symlink():
                    reason = "symlink"
                elif not path.is_dir() or (category == "chrome" and not path.name.startswith("code_sign_clone.")):
                    reason = "outside_selection"
                elif reason := protected(path, retained):
                    pass
                elif not stale(path, time.time() - max_age):
                    reason = "recent"
                else:
                    counts["candidates"] += 1
                    info = path.lstat()
                    selected.append((path, max_age, root, root_identity, (info.st_dev, info.st_ino)))
                    emit("candidate", category=category, path=str(path))
            except OSError as exc:
                reason = "unknown"
                error("inspection", exc, path)
            if reason:
                counts["skipped"] += 1
                emit("skipped", path=str(path), reason=reason)

    inventory = None
    if selected and counts["errors"] == 0:
        try:
            inventory = open_files(args.command_timeout)
            emit("inventory", open_paths=len(inventory))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            error("lsof", exc)
    for path, max_age, root, root_identity, path_identity in selected:
        root_fd = None
        try:
            reason = "unknown_inventory" if inventory is None else None
            if reason is None:
                root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                root_info = os.fstat(root_fd)
                path_info = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
                if (root_info.st_dev, root_info.st_ino) != root_identity:
                    reason = "root_changed_since_scan"
                elif (path_info.st_dev, path_info.st_ino) != path_identity:
                    reason = "changed_since_scan"
                canonical = path.resolve()
                if reason is None and any(p == canonical or canonical in p.parents for p in inventory):
                    reason = "in_use"
            if reason is None:
                reason = "symlink" if path.is_symlink() else protected(path, retained)
            if reason is None and not stale(path, time.time() - max_age):
                reason = "changed_since_scan"
            if reason is None:
                # The recursive idle check can take time. Revalidate both
                # identities afterwards, and bind the effect to the verified
                # root descriptor so an ancestor swap cannot redirect deletion.
                reason = protected(path, retained)
                root_info = root.lstat()
                path_info = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
                if (root_info.st_dev, root_info.st_ino) != root_identity:
                    reason = "root_changed_since_scan"
                elif (path_info.st_dev, path_info.st_ino) != path_identity:
                    reason = "changed_since_scan"
            if reason:
                counts["skipped"] += 1
                emit("skipped", path=str(path), reason=reason)
            elif args.dry_run:
                counts["would_remove"] += 1
                emit("would_remove", path=str(path))
            else:
                shutil.rmtree(path.name, dir_fd=root_fd)
                counts["removed"] += 1
                emit("removed", path=str(path))
        except (OSError, NotImplementedError) as exc:
            counts["skipped"] += 1
            error("removal", exc, path)
        finally:
            if root_fd is not None:
                os.close(root_fd)

    if args.prune_uv_cache:
        if args.dry_run or counts["errors"]:
            emit("uv_prune_skipped", reason="dry_run" if args.dry_run else "earlier_errors")
        else:
            try:
                result = command(["uv", "cache", "prune"], args.command_timeout)
                if result.returncode != 0:
                    raise RuntimeError(f"uv cache prune failed (exit {result.returncode}): {result.stderr.strip()[:2000]}")
                emit("uv_prune", status="complete", output=(result.stdout + result.stderr).strip()[:2000])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                error("uv_prune", exc)
    after = shutil.disk_usage(home).free
    emit("summary", **counts, free_before_bytes=before, free_after_bytes=after,
         working_target_gib=args.working_target_gib,
         target_status="at_or_above_working_target" if after >= args.working_target_gib * 2**30 else "below_working_target",
         roots=[str(root) for _, root, _ in roots], dry_run=args.dry_run)
    return 1 if counts["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
