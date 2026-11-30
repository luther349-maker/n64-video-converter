#!/usr/bin/env bash
# Build a self-contained x86_64 AppImage with Python, GTK 4, FFmpeg and
# libdragon inside it. Only the host kernel/glibc ABI is assumed.
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="$APP_ROOT/dist"
APPDIR="$DIST/N64VideoConverter.AppDir"
TOOL="$DIST/appimagetool.AppImage"
OUTPUT="$DIST/N64-Video-Converter-x86_64.AppImage"
LIBDRAGON_SRC="${LIBDRAGON_SRC:-${N64_INST:-$HOME/.local/opt/libdragon}}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.14 || command -v python3)}"
PYVER="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PYDIR="/usr/lib/python$PYVER"
PYDYN="$(ldd "$PYTHON_BIN" | awk '/libpython/{print $3; exit}')"

if [[ ! -x "$TOOL" ]]; then
    echo "Downloading appimagetool..." >&2
    curl -fL --retry 2 -o "$TOOL" \
        https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-x86_64.AppImage
    chmod +x "$TOOL"
fi
if [[ ! -d "$LIBDRAGON_SRC/bin" ]]; then
    echo "libdragon not found at $LIBDRAGON_SRC (set LIBDRAGON_SRC or N64_INST)" >&2
    exit 1
fi

echo "Building AppDir: $APPDIR"
rm -rf "$APPDIR"
mkdir -p \
    "$APPDIR/usr/bin" \
    "$APPDIR/usr/lib" \
    "$APPDIR/usr/share/applications" \
    "$APPDIR/usr/share/n64-video-converter" \
    "$APPDIR/usr/share/icons/hicolor/256x256/apps" \
    "$APPDIR/usr/share/icons" \
    "$APPDIR/usr/share/fonts/TTF" \
    "$APPDIR/opt" \
    "$APPDIR/cache"

# ---- App and launchers ----------------------------------------------------
cp "$APP_ROOT/n64_video_app.py" "$APPDIR/usr/share/n64-video-converter/"
cp "$APP_ROOT/make_icon.py" "$APPDIR/usr/share/n64-video-converter/"
python3 "$APP_ROOT/make_icon.py" >/dev/null
cp "$DIST/icon.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/n64-video-converter.png"
cp "$DIST/icon.png" "$APPDIR/n64-video-converter.png"

cat > "$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
set -e

APPDIR="${APPDIR:-$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)}"
export APPDIR
# The AppImage mount is read-only, so keep regenerated caches in the user's
# writable cache directory instead of inside $APPDIR.
CACHE="${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/n64-video-converter-appimage"
mkdir -p "$CACHE/fontconfig"

# AppImage paths change on every mount, so regenerate these two caches at run time.
export LD_LIBRARY_PATH="$APPDIR/usr/lib:$APPDIR/opt/libdragon/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export PATH="$APPDIR/usr/bin:$APPDIR/opt/libdragon/bin:$PATH"
export PYTHONHOME="$APPDIR/usr"
export PYTHONPATH="$APPDIR/usr/lib/python@PYVER@/site-packages"
unset PYTHONSTARTUP
export GI_TYPELIB_PATH="$APPDIR/usr/lib/girepository-1.0"
export GDK_PIXBUF_MODULEDIR="$APPDIR/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders"
export GDK_PIXBUF_MODULE_FILE="$CACHE/gdk-pixbuf.loaders"
if [ -d "$GDK_PIXBUF_MODULEDIR" ]; then
    "$APPDIR/usr/bin/gdk-pixbuf-query-loaders" "$GDK_PIXBUF_MODULEDIR"/*.so \
        > "$GDK_PIXBUF_MODULE_FILE" 2>/dev/null || : > "$GDK_PIXBUF_MODULE_FILE"
fi

cat > "$CACHE/fonts.conf" <<FONTCONF
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>$APPDIR/usr/share/fonts/Adwaita</dir>
  <dir>$APPDIR/usr/share/fonts/TTF</dir>
  <cachedir>$CACHE/fontconfig</cachedir>
</fontconfig>
FONTCONF
export FONTCONFIG_FILE="$CACHE/fonts.conf"
export XDG_DATA_DIRS="$APPDIR/usr/share:/usr/share:/usr/local/share"
export GSETTINGS_SCHEMA_DIR="$APPDIR/usr/share/glib-2.0/schemas"
export GTK_DATA_PREFIX="$APPDIR/usr"
export N64_INST="$APPDIR/opt/libdragon"

exec "$APPDIR/usr/bin/python@PYVER@" \
    "$APPDIR/usr/share/n64-video-converter/n64_video_app.py" "$@"
APPRUN
sed -i "s/@PYVER@/$PYVER/g" "$APPDIR/AppRun"
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/n64-video-converter.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=N64 Video ROM Converter
GenericName=Video to N64 ROM Converter
Comment=Turn a video into a bootable 64 MB N64 ROM with H.264 video and ULC audio
Exec=AppRun
Icon=n64-video-converter
Categories=Utility;
Terminal=false
DESKTOP
cp "$APPDIR/n64-video-converter.desktop" \
    "$APPDIR/usr/share/applications/n64-video-converter.desktop"

# ---- Python runtime -------------------------------------------------------
cp -L "$PYTHON_BIN" "$APPDIR/usr/bin/python$PYVER"
cp -a "$PYDIR" "$APPDIR/usr/lib/"
cp -L "$PYDYN" "$APPDIR/usr/lib/$(basename "$PYDYN")" 2>/dev/null || true
ln -sf "python$PYVER" "$APPDIR/usr/bin/python3"

# The host Python has many unrelated packages installed. The app only needs
# PyGObject; copying the rest would also drag Qt, KDE, libvirt and Imath shared
# libraries into the dependency closure below.
SITE="$APPDIR/usr/lib/python$PYVER/site-packages"
if [[ -d "$SITE" ]]; then
    find "$SITE" -mindepth 1 -maxdepth 1 \
        ! -name gi ! -name 'PyGObject-*.dist-info' \
        -exec rm -rf {} +
fi
rm -rf \
    "$APPDIR/usr/lib/python$PYVER"/config-* \
    "$APPDIR/usr/lib/python$PYVER/include" \
    "$APPDIR/usr/lib/python$PYVER/ensurepip" \
    "$APPDIR/usr/lib/python$PYVER/idlelib" \
    "$APPDIR/usr/lib/python$PYVER/tkinter" \
    "$APPDIR/usr/lib/python$PYVER/test" \
    "$APPDIR/usr/lib/python$PYVER/venv" \
    "$APPDIR/usr/lib/python$PYVER/lib2to3" \
    "$APPDIR/usr/lib/python$PYVER/unittest"
find "$APPDIR/usr/lib/python$PYVER" -type d -name __pycache__ -prune -exec rm -rf {} +
# The stdlib tkinter package is gone, and this extension would otherwise be
# copied with an unresolvable libtk dependency.
if [[ -d "$APPDIR/usr/lib/python$PYVER/lib-dynload" ]]; then
    find "$APPDIR/usr/lib/python$PYVER/lib-dynload" -type f -name '_tkinter*.so' -delete
fi

# ---- External tools and libdragon ----------------------------------------
for tool in ffmpeg ffprobe make gdk-pixbuf-query-loaders; do
    cp -L "$(command -v "$tool")" "$APPDIR/usr/bin/$tool"
done
cp -a "$LIBDRAGON_SRC" "$APPDIR/opt/libdragon"
# Manuals and GCC dev docs are not used by the converter at runtime. The
# generated ROM is plain C and uses no LTO, so the C++ front end, LTO backend
# and debugger have no runtime rule here. Keep libstdc++/libsupc++: libdragon's
# link step pulls them in even for C programs.
rm -rf "$APPDIR/opt/libdragon/share/man" "$APPDIR/opt/libdragon/share/info"
rm -f "$APPDIR/opt/libdragon/bin/mips64-elf-gdb" \
    "$APPDIR/opt/libdragon/bin/mips64-elf-lto-dump"
find "$APPDIR/opt/libdragon/libexec/gcc/mips64-elf" -type f \
    \( -name cc1plus -o -name lto1 -o -name lto-wrapper \) -delete
# n64.mk compiles with -mabi=o64, GCC's default multilib here. The o32, n32
# and eabi newlib/libgcc variants are never selected by the generated project.
for dir in "$APPDIR"/opt/libdragon/mips64-elf/lib/{o32,n32,eabi} \
           "$APPDIR"/opt/libdragon/lib/gcc/mips64-elf/*/{o32,n32,eabi,plugin} \
           "$APPDIR"/opt/libdragon/libexec/gcc/mips64-elf/*/{plugin,install-tools}; do
    rm -rf "$dir"
done
rm -f "$APPDIR"/opt/libdragon/libexec/gcc/mips64-elf/*/g++-mapper-server

# ---- GTK/GI resources -----------------------------------------------------
cp -a /usr/lib/girepository-1.0 "$APPDIR/usr/lib/"
# The host has typelibs for hundreds of unrelated namespaces. Keep only the
# GTK 4 / GObject ones the app imports plus their GI dependencies.
find "$APPDIR/usr/lib/girepository-1.0" -maxdepth 1 -type f -name '*.typelib' \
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
cp -a /usr/share/gtk-4.0 "$APPDIR/usr/share/"
cp -a /usr/share/glib-2.0 "$APPDIR/usr/share/"
cp -a /usr/share/mime "$APPDIR/usr/share/"
cp -a /usr/share/icons/Adwaita "$APPDIR/usr/share/icons/"
cp /usr/share/icons/hicolor/index.theme "$APPDIR/usr/share/icons/hicolor/" 2>/dev/null || true
cp -a /usr/share/icons/hicolor "$APPDIR/usr/share/icons/.hicolor-system" 2>/dev/null || true
mkdir -p "$APPDIR/usr/share/fonts/Adwaita"
cp -a /usr/share/fonts/Adwaita/. "$APPDIR/usr/share/fonts/Adwaita/"
cp /usr/share/fonts/TTF/DejaVuSans*.ttf "$APPDIR/usr/share/fonts/TTF/"
mkdir -p "$APPDIR/usr/lib/gdk-pixbuf-2.0/2.10.0"
cp -a /usr/lib/gdk-pixbuf-2.0/2.10.0/loaders \
    "$APPDIR/usr/lib/gdk-pixbuf-2.0/2.10.0/"

# The UI never opens an emoji chooser or uses GtkBuilder/valgrind helpers, and
# only the regular/bold sans faces are needed for widgets and headings. The
# system hicolor theme is already reachable through /usr/share in the AppRun.
rm -rf "$APPDIR/usr/share/gtk-4.0/emoji" \
       "$APPDIR/usr/share/gtk-4.0/valgrind" \
       "$APPDIR/usr/share/gtk-4.0/gtk4builder.rng" \
       "$APPDIR/usr/share/icons/.hicolor-system"
find "$APPDIR/usr/share/fonts/TTF" -type f \
    ! -name DejaVuSans.ttf ! -name DejaVuSans-Bold.ttf -delete
find "$APPDIR/usr/share/fonts/Adwaita" -type f \
    ! -name AdwaitaSans-Regular.ttf -delete

# ---- Shared-library closure -----------------------------------------------
echo "Collecting shared libraries..."
SEEDS=(
    "$APPDIR/usr/bin/python$PYVER"
    "$APPDIR/usr/bin/ffmpeg"
    "$APPDIR/usr/bin/ffprobe"
    "$APPDIR/usr/bin/make"
    "$APPDIR/usr/bin/gdk-pixbuf-query-loaders"
    /usr/lib/libgtk-4.so.1
    /usr/lib/libgdk_pixbuf-2.0.so.0
)
while IFS= read -r -d '' file; do SEEDS+=("$file"); done \
    < <(find "$APPDIR/usr/lib/python$PYVER" -type f -name '*.so' -print0)
while IFS= read -r -d '' file; do SEEDS+=("$file"); done \
    < <(find "$APPDIR/opt/libdragon/bin" -type f -executable -print0)
while IFS= read -r -d '' file; do SEEDS+=("$file"); done \
    < <(find "$APPDIR/usr/lib/gdk-pixbuf-2.0" -type f -name '*.so' -print0)
python3 "$APP_ROOT/copy_elf_deps.py" "$APPDIR/usr/lib" "${SEEDS[@]}"

echo "AppDir size: $(du -sh "$APPDIR" | cut -f1)"

# ---- AppImage -------------------------------------------------------------
echo "Creating AppImage: $OUTPUT"
rm -f "$OUTPUT"
"$TOOL" --comp xz -n "$APPDIR" "$OUTPUT"
chmod +x "$OUTPUT"
echo "Done: $OUTPUT ($(du -sh "$OUTPUT" | cut -f1))"
