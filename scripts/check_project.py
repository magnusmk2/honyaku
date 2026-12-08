#!/usr/bin/env python3
"""Checks that the published source is complete and carries nothing private. Run: python3 -I scripts/check_project.py"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_FILE_SIZE = 1_000_000
REQUIRED = ["README.md", "LICENSE", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "install.sh", "bin/honyaku",
            "honyaku/engine-config.json", "config.example.toml", "glossary.example.txt"]
EXECUTABLE = ["install.sh", "bin/honyaku", "scripts/check_project.py", "scripts/benchmark.py", "tests/cachyos/start.sh",
              "tests/cachyos/sync.sh", "tests/cachyos/u.sh", "tests/cachyos/run_tests.sh",
              "tests/cachyos/stubs/hyprctl", "tests/cachyos/stubs/notify-send"]
# The container test user's home is a neutral, intended path.
HOME_PATH = re.compile("/" + "home/" + r"(?!tester\b)[A-Za-z0-9_.-]+")
PRIVATE_IP = re.compile(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")
SECRET = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-[A-Za-z0-9]{20,}|\bgh[pousr]_[A-Za-z0-9]{30,}")
errors = []


def fail(message: str) -> None:
    errors.append(message)


def main() -> None:
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True,
                           text=True).stdout.split("\0")
    files = [f for f in files if f]
    for required in REQUIRED:
        if required not in files:
            fail(f"required file missing: {required}")
    for relative in files:
        path = ROOT / relative
        if path.is_symlink():
            fail(f"symlinks are not allowed in published source: {relative}")
            continue
        data = path.read_bytes()
        if len(data) > MAX_FILE_SIZE:
            fail(f"file too large: {relative}")
        if b"\0" in data:
            fail(f"binary file not allowed: {relative}")
            continue
        text = data.decode("utf-8", errors="replace")
        if relative != "scripts/check_project.py":
            if HOME_PATH.search(text):
                fail(f"personal home path found in {relative}")
            if PRIVATE_IP.search(text):
                fail(f"private network address found in {relative}")
            if SECRET.search(text):
                fail(f"key or token found in {relative}")
        if relative.endswith(".py") or relative in ("bin/honyaku", "tests/cachyos/stubs/hyprctl"):
            try:
                compile(text, relative, "exec")
            except SyntaxError as e:
                fail(f"does not compile: {relative}: {e}")
        if relative.endswith(".json"):
            try:
                json.loads(text)
            except ValueError as e:
                fail(f"invalid JSON: {relative}: {e}")
    for relative in EXECUTABLE:
        if relative in files and not (ROOT / relative).stat().st_mode & 0o111:
            fail(f"not executable: {relative}")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        sys.exit(1)
    print(f"ok: {len(files)} files checked")


if __name__ == "__main__":
    main()
