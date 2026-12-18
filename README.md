# Hogs

Shows what is hogging a Mac's disk, says what looks removable, and deletes it if you ask.

```
20.7 GB free of 245   (files 162, Nix 26, rest macOS)

SAFE  comes back by itself, 2.6 GB
   1.8  ~/.cache/uv                     uv downloads: uv cache prune
   0.3  ~/Library/Developer/Xcode/...   Xcode build output, if no build is running

ASK  probably removable, check first, 18.8 GB
   2.7  ~/.Trash                        Trash: empty it if nothing needs restoring
...
```

| Command | What it does |
|---|---|
| `hogs` | Report. Never deletes |
| `hogs --json` | Same, with full paths and bytes |
| `hogs clean` | Delete the SAFE section |
| `hogs clean ask` | Delete the ASK section |
| `hogs clean --pick` | Choose ASK items by number |

With Nix, the report also lists the programs you installed by the space that comes back
when you remove them, instead of raw store paths. Files several programs share are one row
naming all of them.

`clean` lists everything, asks once, then deletes permanently. It skips files in use, folders
of running agent sessions, and anything your LaunchAgents point to. It warns about recent
changes and uncommitted or unpushed code. In a script it only lists, unless you add `--yes`.

Verdicts come from a folder's location, not its contents. Read the list before saying yes.

## Install

```sh
nix run github:alexjmiller5/hogs
```

Or with home-manager, using `inputs.hogs.homeManagerModules.default`:

```nix
programs.hogs = {
  enable = true;
  settings.rules = [
    { verdict = "KEEP"; path = "~/Recordings"; note = "masters, no other copy"; }
  ];
};
```

Without Nix, run `scripts/hogs.py` with Python 3.12 or newer. macOS only.

## Your own rules

`~/.config/hogs/config.toml` (or `--config`, or `$HOGS_CONFIG`). The first match wins, and your
rules come before the built-in ones.

```toml
[[rules]]
verdict = "SAFE"                      # SAFE, ASK or KEEP
path = "~/.local/state/backup/cache"  # * matches one folder level
note = "backup cache"
idle = ["restic"]                     # optional: skip while this program runs
command = ["restic", "cache", "--cleanup"]  # optional: run this instead of deleting
```

A path ending in a fixed name is emptied; a path with `*` is removed. A KEEP rule inside a
folder you delete is left in place.

macOS hides some folders from the terminal. Give it Full Disk Access to count them.

## Daily sweep

`hogs-sweep` removes Chrome's per-launch signing clones left by killed Chromes and Xcode
DerivedData entries idle for 14 days, skipping anything open or marked `.keep`/`.pending`.
Preview with `hogs-sweep --dry-run`. The home-manager module runs it daily at 04:30 with
`programs.hogs.sweep.enable = true`; log at `~/Library/Logs/hogs-sweep.log`.
