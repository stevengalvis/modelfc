"""Run sibling check_*.py modules, each exposing check(root, tracked_paths)."""

import argparse
import importlib
import os
from pathlib import Path
import subprocess


def tracked_paths(root):
    output = subprocess.check_output(
        ["git", "ls-files", "--cached", "-z"], cwd=root,
    )
    return {Path(os.fsdecode(path)) for path in output.split(b"\0") if path}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        paths = tracked_paths(root)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Static checks failed to list tracked files: {error}")
        return 1

    failed = False
    for path in sorted(Path(__file__).resolve().parent.glob("check_*.py")):
        if not path.is_file() or path.name.endswith("_test.py"):
            continue
        try:
            module_name = f"{__package__}.{path.stem}" if __package__ else path.stem
            findings = list(importlib.import_module(module_name).check(root, paths))
        except Exception as error:
            findings = [f"{type(error).__name__}: {error}"]
        print(f"{path.stem}: {'FAIL' if findings else 'PASS'}")
        for finding in findings:
            print(f"  {finding}")
        failed |= bool(findings)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
