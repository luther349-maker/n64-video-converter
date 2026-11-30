#!/usr/bin/env bash
# Build a self-contained Windows bundle with Python, GTK 4, FFmpeg, GNU make
# and the libdragon preview toolchain inside it.
#
# Run this from an MSYS2 UCRT64 shell:
#   bash build_windows.sh
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="$APP_ROOT/dist"
OUT_DIR="$DIST/windows"
BUNDLE="$OUT_DIR/N64VideoConverter"
TOOLCHAIN_URL="https://github.com/n64brew/libdragon/releases/download/toolchain-continuous-prerelease/gcc-toolchain-mips64-win64.zip"
LIBDRAGON_REPO="${LIBDRAGON_REPO:-https://github.com/n64brew/libdragon.git}"
LIBDRAGON_BRANCH="${LIBDRAGON_BRANCH:-preview}"
SDK_TMP="/tmp/n64vc-win-sdk"

if [[ "${MSYSTEM:-}" != "UCRT64" ]]; then
    echo "Run this script from the MSYS2 UCRT64 shell (MSYSTEM=UCRT64)." >&2
    exit 1
fi

echo "Installing MSYS2 build dependencies..."
pacman -S --noconfirm --needed \
    base-devel git curl unzip zip \
    mingw-w64-ucrt-x86_64-gcc \
    mingw-w64-ucrt-x86_64-make \
    mingw-w64-ucrt-x86_64-python \
    mingw-w64-ucrt-x86_64-python-gobject \
    mingw-w64-ucrt-x86_64-gtk4 \
    mingw-w64-ucrt-x86_64-ffmpeg

PYVER="$(/ucrt64/bin/python.exe -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
echo "Python: $PYVER"

# ---- libdragon toolchain and preview SDK ----------------------------------
# Build in /tmp (a space-free path) even when this repository lives somewhere
# with spaces. libdragon's build scripts are sensitive to spaces in paths; the
# generated per-project Makefile handles them via short-path conversion.
echo "Downloading the libdragon MIPS64 toolchain..."
mkdir -p "$DIST" "$SDK_TMP/inst" "$SDK_TMP/src"
curl -fL --retry 3 -o "$DIST/gcc-toolchain-mips64-win64.zip" "$TOOLCHAIN_URL"
unzip -oq "$DIST/gcc-toolchain-mips64-win64.zip" -d "$SDK_TMP/inst"

if [[ ! -d "$SDK_TMP/src/libdragon/.git" ]]; then
    git clone --depth 1 --branch "$LIBDRAGON_BRANCH" \
        "$LIBDRAGON_REPO" "$SDK_TMP/src/libdragon"
fi

echo "Building libdragon ($LIBDRAGON_BRANCH) into $SDK_TMP/inst..."
(
    cd "$SDK_TMP/src/libdragon"
    export N64_INST="$SDK_TMP/inst"
    export PATH="$N64_INST/bin:/ucrt64/bin:/usr/bin:$PATH"
    ./build.sh --no-examples
)

for tool in videoconv64.exe audioconv64.exe mkdfs.exe; do
    if [[ ! -f "$SDK_TMP/inst/bin/$tool" ]]; then
        echo "Expected libdragon tool not found: $SDK_TMP/inst/bin/$tool" >&2
        exit 1
    fi
done

# ---- Assemble the portable bundle ----------------------------------------
echo "Assembling $BUNDLE"
rm -rf "$BUNDLE"
mkdir -p "$BUNDLE/app" "$BUNDLE/libdragon" "$BUNDLE/msys64"

cp "$APP_ROOT/n64_video_app.py" "$BUNDLE/app/"
cp "$APP_ROOT/windows_launcher.py" "$BUNDLE/app/"
cp -a "$SDK_TMP/inst/." "$BUNDLE/libdragon/"

# n64.mk compiles with -mabi=o64 (GCC's default multilib here). The other
# newlib/libgcc ABI variants and the LTO/C++ module helpers are never used by
# the generated plain-C project. Keep the root o64 libraries and libstdc++.
for dir in "$BUNDLE"/libdragon/mips64-elf/lib/{o32,n32,eabi} \
           "$BUNDLE"/libdragon/lib/gcc/mips64-elf/*/{o32,n32,eabi,plugin} \
           "$BUNDLE"/libdragon/libexec/gcc/mips64-elf/*/{plugin,install-tools}; do
    rm -rf "$dir"
done
# Keep liblto_plugin.so: n64.mk links with -fuse-linker-plugin via g++.
rm -f "$BUNDLE"/libdragon/libexec/gcc/mips64-elf/*/g++-mapper-server

# MSYS2 environments are relocatable as long as their directory layout is
# kept intact: the bundled bash.exe resolves /ucrt64 and /usr relative to the
# copy of the MSYS2 root we place next to it.
cp -a /ucrt64 "$BUNDLE/msys64/"
cp -a /usr "$BUNDLE/msys64/"
cp -a /etc "$BUNDLE/msys64/"

# The bundled Python only needs PyGObject. Other host packages (pip, Qt
# bindings, etc.) would otherwise be copied into the portable bundle.
PYROOT="$BUNDLE/msys64/ucrt64/lib/python$PYVER"
SITE="$PYROOT/site-packages"
if [[ -d "$SITE" ]]; then
    find "$SITE" -mindepth 1 -maxdepth 1 \
        ! -name gi ! -name 'PyGObject-*.dist-info' \
        -exec rm -rf {} +
fi
rm -rf \
    "$PYROOT"/config-* \
    "$PYROOT"/include \
    "$PYROOT"/ensurepip \
    "$PYROOT"/idlelib \
    "$PYROOT"/tkinter \
    "$PYROOT"/test \
    "$PYROOT"/venv \
    "$PYROOT"/lib2to3 \
    "$PYROOT"/unittest \
    "$PYROOT"/turtledemo 2>/dev/null || true
find "$PYROOT" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
find "$PYROOT/lib-dynload" -type f -name '_tkinter*.pyd' -delete 2>/dev/null || true

# Only the GTK 4 / GObject typelibs imported by the app and their GI
# dependencies are needed.
TYPES="$BUNDLE/msys64/ucrt64/lib/girepository-1.0"
if [[ -d "$TYPES" ]]; then
    find "$TYPES" -maxdepth 1 -type f -name '*.typelib' \
        ! -name 'Gtk-4.0.typelib' \
        ! -name 'Gdk-4.0.typelib' \
        ! -name 'Gsk-4.0.typelib' \
        ! -name 'Gio-2.0.typelib' \
        ! -name 'GModule-2.0.typelib' \
        ! -name 'GLib-2.0.typelib' \
        ! -name 'GObject-2.0.typelib' \
        ! -name 'GdkPixbuf-2.0.typelib' \
        ! -name 'Pango-1.0.typelib' \
        ! -name 'PangoCairo-1.0.typelib' \
        ! -name 'cairo-1.0.typelib' \
        ! -name 'Graphene-1.0.typelib' \
        ! -name 'HarfBuzz-0.0.typelib' \
        ! -name 'freetype2-2.0.typelib' \
        -delete
fi

# These are build-time only; dropping them saves several hundred MB.
rm -rf \
    "$BUNDLE/msys64/ucrt64/include" \
    "$BUNDLE/msys64/ucrt64/share/doc" \
    "$BUNDLE/msys64/ucrt64/share/man" \
    "$BUNDLE/msys64/ucrt64/share/locale" \
    "$BUNDLE/msys64/usr/share/doc" \
    "$BUNDLE/msys64/usr/share/man" \
    "$BUNDLE/msys64/usr/share/locale" \
    "$BUNDLE/msys64/var/cache/pacman" 2>/dev/null || true

# Static/import libraries, host compiler internals and package-manager files
# are build-time only. Runtime DLLs stay under ucrt64/bin and usr/bin. Do not
# prune libdragon's .a files: the generated Makefile links them into ROMs.
find "$BUNDLE/msys64" -type f \
    \( -name '*.a' -o -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true
rm -rf \
    "$BUNDLE/msys64/ucrt64/lib/gcc" \
    "$BUNDLE/msys64/ucrt64/x86_64-w64-mingw32" \
    "$BUNDLE/msys64/usr/lib/gcc" \
    "$BUNDLE/msys64/usr/x86_64-pc-cygwin" \
    "$BUNDLE/msys64/usr/lib/perl5" \
    "$BUNDLE/msys64/usr/share/perl5" \
    "$BUNDLE/msys64/usr/bin/perl.exe" \
    "$BUNDLE/msys64/usr/lib/git-core" \
    "$BUNDLE/msys64/usr/share/git-core" \
    "$BUNDLE/msys64/usr/share/git" 2>/dev/null || true
find "$BUNDLE/msys64/usr/bin" -maxdepth 1 -type f -name 'git*.exe' -delete 2>/dev/null || true
rm -rf \
    "$BUNDLE/msys64/usr/bin/pacman.exe" \
    "$BUNDLE/msys64/usr/bin/pacman-conf.exe" \
    "$BUNDLE/msys64/usr/bin/pactree.exe" \
    "$BUNDLE/msys64/usr/bin/testpkg.exe" \
    "$BUNDLE/msys64/usr/lib/pacman" \
    "$BUNDLE/msys64/usr/share/pacman" \
    "$BUNDLE/msys64/var/lib/pacman" 2>/dev/null || true

# Host compiler drivers and download/build helpers are build-time only: the
# SDK has its own cross tools, and the generated Makefile only shells out to
# mkdir/rm/cp/mv, uname, cygpath and objdump (used by n64sym).
rm -f "$BUNDLE"/msys64/ucrt64/bin/{gcc,g++,cc,c++,cpp,ld,ld.bfd,ld.gold,as,windres,dlltool,gfortran,gcov,mingw32-make,cmake,ninja,meson,pkg-config,pkgconf,curl,unzip,zip,perl}.exe 2>/dev/null || true
rm -f "$BUNDLE"/msys64/usr/bin/{curl,unzip,zip,perl,tar}.exe 2>/dev/null || true
find "$BUNDLE"/msys64/ucrt64/bin "$BUNDLE"/msys64/usr/bin -maxdepth 1 \
    -type f -name 'git*.exe' -delete 2>/dev/null || true

# GTK's emoji chooser is not used by this UI.
rm -rf "$BUNDLE"/msys64/ucrt64/share/gtk-4.0/emoji \
       "$BUNDLE"/msys64/usr/share/gtk-4.0/emoji 2>/dev/null || true

for runtime_file in \
    ucrt64/bin/python.exe ucrt64/bin/pythonw.exe ucrt64/bin/ffmpeg.exe \
    ucrt64/bin/ffprobe.exe ucrt64/bin/gdk-pixbuf-query-loaders.exe \
    usr/bin/bash.exe usr/bin/sh.exe usr/bin/make.exe
do
    if [[ ! -f "$BUNDLE/msys64/$runtime_file" ]]; then
        echo "Pruning removed required runtime file: $runtime_file" >&2
        exit 1
    fi
done
for tool in cygpath.exe uname.exe mkdir.exe rm.exe cp.exe mv.exe objdump.exe; do
    if [[ ! -f "$BUNDLE/msys64/usr/bin/$tool" &&
          ! -f "$BUNDLE/msys64/ucrt64/bin/$tool" ]]; then
        echo "Pruning removed required shell tool: $tool" >&2
        exit 1
    fi
done

/ucrt64/bin/python.exe "$APP_ROOT/make_icon.py" >/dev/null
cp "$DIST/icon.png" "$BUNDLE/icon.png"

# Compile two real Win32 launchers: a GUI one (no console) and a CLI one
# (waits for the child and returns its exit code).
echo "Compiling launchers..."
/ucrt64/bin/gcc.exe -municode -mwindows -O2 \
    -o "$BUNDLE/N64 Video Converter.exe" \
    "$APP_ROOT/windows_launcher.c" -lshell32
/ucrt64/bin/gcc.exe -municode -mconsole -DCLI_LAUNCHER -O2 \
    -o "$BUNDLE/N64 Video Converter CLI.exe" \
    "$APP_ROOT/windows_launcher.c" -lshell32

cat > "$BUNDLE/README.txt" <<README
N64 Video ROM Converter for Windows (x86_64)

Double-click "N64 Video Converter.exe" to start the graphical app.
For scripted use, open Command Prompt in this folder and run:

  "N64 Video Converter CLI.exe" --cli --source movie.mp4 --output movie.z64

Everything needed is bundled: Python, GTK 4, FFmpeg, GNU make, a POSIX shell
and the libdragon preview toolchain. No installation is required; unzip the
folder anywhere and run the launcher. The first launch creates small caches
under %LOCALAPPDATA%\N64VideoConverter.

To rebuild the bundle, run build_windows.sh from an MSYS2 UCRT64 shell.
README

# ---- Zip ------------------------------------------------------------------
OUTPUT="$OUT_DIR/N64-Video-Converter-Windows-x86_64.zip"
echo "Creating $OUTPUT"
rm -f "$OUTPUT"
(
    cd "$OUT_DIR"
    zip -q -r "$OUTPUT" "N64VideoConverter"
)

echo "Done: $OUTPUT ($(du -sh "$OUTPUT" | cut -f1))"
