#!/usr/bin/env python3
"""Set up the bundled Windows runtime, then start the converter app.

The compiled launchers in the bundle start this script with the bundled
Python. Keeping the environment setup in Python makes it easy to regenerate
the GDK pixbuf loader cache, whose paths depend on where the zip was unpacked.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import traceback
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
MSYS = APP_ROOT / "msys64"
UCRT = MSYS / "ucrt64"
USR = MSYS / "usr"
BIN = UCRT / "bin"
LIBDRAGON = APP_ROOT / "libdragon"
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "N64VideoConverter"


def prepend_path(name: str, paths: list[Path]) -> None:
    current = os.environ.get(name)
    parts = [str(path) for path in paths]
    if current:
        parts.append(current)
    os.environ[name] = os.pathsep.join(parts)


def configure_environment() -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    config_home = CACHE / "config"
    cache_home = CACHE / "cache"
    config_home.mkdir(exist_ok=True)
    cache_home.mkdir(exist_ok=True)
    prepend_path("PATH", [BIN, USR / "bin", LIBDRAGON / "bin"])

    os.environ["MSYSTEM"] = "UCRT64"
    # Native mingw make.exe needs a Windows path here to find the bundled sh.
    os.environ["SHELL"] = str(USR / "bin" / "bash.exe")
    os.environ["XDG_CONFIG_HOME"] = str(config_home)
    os.environ["XDG_CACHE_HOME"] = str(cache_home)
    os.environ["N64_INST"] = str(LIBDRAGON)
    os.environ["PYTHONUTF8"] = "1"
    os.environ["GI_TYPELIB_PATH"] = str(UCRT / "lib" / "girepository-1.0")

    loader_dirs = sorted((UCRT / "lib" / "gdk-pixbuf-2.0").glob("*/loaders"))
    if loader_dirs:
        loaders = loader_dirs[0]
        os.environ["GDK_PIXBUF_MODULEDIR"] = str(loaders)
        cache_file = CACHE / "gdk-pixbuf.loaders"
        os.environ["GDK_PIXBUF_MODULE_FILE"] = str(cache_file)
        query = BIN / "gdk-pixbuf-query-loaders.exe"
        modules = sorted(loaders.glob("*.dll")) or sorted(loaders.glob("*.so"))
        if query.is_file() and modules:
            with cache_file.open("w", encoding="utf-8") as handle:
                subprocess.run(
                    [str(query), *(str(module) for module in modules)],
                    stdout=handle,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )

    schemas = UCRT / "share" / "glib-2.0" / "schemas"
    if schemas.is_dir():
        os.environ["GSETTINGS_SCHEMA_DIR"] = str(schemas)
    fontconfig = MSYS / "etc" / "fonts"
    if fontconfig.is_dir():
        os.environ["FONTCONFIG_PATH"] = str(fontconfig)
    os.environ["GTK_DATA_PREFIX"] = str(UCRT)
    data_dirs = [str(UCRT / "share"), str(USR / "share")]
    if os.environ.get("XDG_DATA_DIRS"):
        data_dirs.append(os.environ["XDG_DATA_DIRS"])
    os.environ["XDG_DATA_DIRS"] = os.pathsep.join(data_dirs)


def main() -> int:
    configure_environment()
    sys.path.insert(0, str(APP_ROOT / "app"))
    import n64_video_app

    return n64_video_app.main()


def show_error(text: str, console: bool) -> None:
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        (CACHE / "error.log").write_text(text, encoding="utf-8")
    except OSError:
        pass
    if console or sys.stdout is None:
        print(text, file=sys.stderr)
        return
    try:
        ctypes.windll.user32.MessageBoxW(
            None, text[-2000:], "N64 Video ROM Converter", 0x10
        )
    except (AttributeError, OSError):
        pass


if __name__ == "__main__":
    console_mode = any(arg.lower() == "--cli" for arg in sys.argv[1:])
    try:
        result = main()
    except BaseException:
        show_error(traceback.format_exc(), console_mode)
        result = 1
    sys.exit(result)
