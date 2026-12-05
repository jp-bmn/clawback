"""Guardrail: fail if changes touch paths agents aren't allowed to write.

Usage (from the repo root):
    python -m scripts.check_agent_paths              # compares against origin/main
    python -m scripts.check_agent_paths --base HEAD~3
Run it on an agent's branch or after an agent's commits, before merging.
"""
from __future__ import annotations

import argparse
import subprocess
import sys

ALLOWED_PREFIXES = ("tests/", "data/seed/")
ALLOWED_FILES = {"README.md"}
PROTECTED_IN_ALLOWED = {"tests/conftest.py"}


def changed_files(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"], capture_output=True, text=True
    )
    if out.returncode != 0:
        out = subprocess.run(["git", "diff", "--name-only", base], capture_output=True, text=True)
    files = set(out.stdout.split())
    staged = subprocess.run(["git", "diff", "--name-only", "--cached"], capture_output=True, text=True)
    unstaged = subprocess.run(["git", "diff", "--name-only"], capture_output=True, text=True)
    files |= set(staged.stdout.split()) | set(unstaged.stdout.split())
    return sorted(files)


def allowed(path: str) -> bool:
    if path in PROTECTED_IN_ALLOWED:
        return False
    return path in ALLOWED_FILES or path.startswith(ALLOWED_PREFIXES)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="origin/main")
    args = ap.parse_args()
    files = changed_files(args.base)
    bad = [f for f in files if not allowed(f)]
    if bad:
        print("Agent changes outside allowed paths:")
        for f in bad:
            print(f"  {f}")
        print("Allowed: tests/ (not conftest.py), data/seed/, README.md")
        return 1
    print(f"OK: {len(files)} changed file(s), all in allowed paths.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
