test:
    python3 -B scripts/test_hogs.py
    python3 -B scripts/test_sweep.py

check: test
    nix flake check

run *args:
    python3 -B scripts/hogs.py {{args}}
