#!/usr/bin/env python3
"""Copy the ELF dependency closure of the given files into a target lib dir.

This is deliberately small and dependency-free: AppImageKit's linuxdeploy is
not installed here, so we use `ldd` recursively instead. Symlinked libraries
are copied by value under their SONAME so the result stays relocatable.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys


def is_elf(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def parse_ldd(path: str, libdir: str) -> list[str]:
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = libdir + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    try:
        result = subprocess.run(
            ["ldd", path],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []

    deps: list[str] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if "=>" in line:
            candidate = line.split("=>", 1)[1].strip().split("(", 1)[0].strip()
        elif stripped.startswith("/"):
            candidate = stripped.split()[0]
        else:
            continue
        if not candidate or candidate == "not found":
            continue
        if candidate.startswith("linux-vdso") or os.path.basename(candidate).startswith("ld-linux"):
            continue
        deps.append(candidate)
    return deps


def main() -> int:
    if len(sys.argv) < 3:
        print(f"usage: {sys.argv[0]} LIBDIR FILE [FILE...]", file=sys.stderr)
        return 2

    libdir = os.path.abspath(sys.argv[1])
    os.makedirs(libdir, exist_ok=True)
    copied: set[str] = set()
    queue = list(sys.argv[2:])

    while queue:
        source = queue.pop(0)
        if not os.path.isfile(source) or not is_elf(source):
            continue

        for dependency in parse_ldd(source, libdir):
            if not os.path.exists(dependency):
                continue
            real = os.path.realpath(dependency)
            soname = os.path.basename(dependency)
            targets = [soname]
            real_name = os.path.basename(real)
            if real_name != soname:
                targets.append(real_name)

            for name in targets:
                if name in copied:
                    continue
                destination = os.path.join(libdir, name)
                if os.path.abspath(real) == os.path.abspath(destination):
                    copied.add(name)
                    continue
                shutil.copy2(real, destination, follow_symlinks=True)
                copied.add(name)
                queue.append(destination)

    print(f"copied {len(copied)} shared libraries into {libdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
