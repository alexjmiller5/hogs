# Hogs

Python CLIs for macOS, standard library only: `scripts/hogs.py` (report and clean, tests
`scripts/test_hogs.py`) and `scripts/sweep.py` (`hogs-sweep`: stale Chrome signing clones and
Xcode DerivedData, run daily by `programs.hogs.sweep` in `home-manager.nix`; `--dry-run`,
`--chrome-only`, `--protect-path`; `.keep`/`.pending` retain a candidate; tests
`scripts/test_sweep.py`). Python because the time goes to `du`, not to this code.

- `RULES` holds only folders any Mac may have. Anything about one person's machine goes in
  their `config.toml`, never here.
- A verdict is a guess from the path. `clean` must keep skipping items in use, leaving
  protected folders inside a deleted one, and asking first. Every change there needs a test.
- Config errors stop the run: a dropped KEEP rule could get its folder deleted.
- Tests delete only inside temporary folders. Never run `clean --yes` to test.
- stdout carries the report, stderr progress and errors. `--json` keys are an interface.
- `just test` before pushing. Bump `VERSION` when behavior changes.
