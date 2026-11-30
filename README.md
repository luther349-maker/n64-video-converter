# N64 Video ROM Converter

A small GTK4 desktop app that turns **any video file** into a bootable Nintendo
64 ROM using libdragon's preview APIs, automatically.

## What it does

1. Reads the source with `ffprobe`.
2. Makes a 20-second analysis clip with `ffmpeg`.
3. Measures several H.264 + ULC encode profiles **in parallel** on that clip
   and picks the **highest-quality profile that fits a 64 MB ROM**.
4. Encodes the full video with H.264 video + ULC audio and a seek table.
5. Generates a libdragon player using `fmv_play()`. Audio is the master clock,
   so picture and sound stay synced; video frames are skipped/seeked as needed.
6. Builds a `.z64` ROM with the Expansion Pak required and a deeper decode-ahead
   buffer. The player has the OSD, pause, seek, frame-step and volume controls.

If even the smallest profile would overflow 64 MB, it stops with a clear
**"Video is too long"** dialog that shows the estimated data size and roughly
how many minutes a 64 MB ROM can hold at minimum settings.

## Profiles (best → smallest)

| Profile | Video | Audio | Notes |
| --- | --- | --- | --- |
| High | 320×176 / 24 fps / q85 | stereo 96 kbps | Short clips only |
| Quality | 320×176 / 24 fps / q75 | stereo 64 kbps | Big Buck Bunny settings |
| Balanced | 320×176 / 24 fps / q70 | stereo 48 kbps | |
| Compact | 288×160 / 20 fps / q60 | mono 32 kbps | |
| Small | 256×144 / 16 fps / q45 | mono 24 kbps | |
| Tiny | 192×112 / 12 fps / q30 | mono 20 kbps | |
| Emergency | 160×96 / 8 fps / CRF 42 | mono 16 kbps | Last resort, rough picture |

The app starts at the profile you choose (default: **Auto**, i.e. High) and
walks downward until it fits. It also re-checks the real full encode, so a bad
sample estimate cannot produce an oversized ROM.

## Run

### Windows

Download `N64-Video-Converter-Windows-x86_64.zip` from a
[release](https://github.com/luther349-maker/n64-video-converter/releases) that
includes it (or build it as described below), unzip it anywhere, and
double-click **`N64 Video Converter.exe`**. Nothing else needs to be installed:
the zip contains Python, GTK 4, FFmpeg, GNU make, a POSIX shell and the
libdragon toolchain. If Windows short (8.3) names are disabled on your drive,
extract to a path without spaces.

For scripted conversions, use the console launcher:

```cmd
"N64 Video Converter CLI.exe" --cli --source "C:\Videos\movie.mp4" --output "C:\Videos\movie.z64" --title "My Movie"
```

### Linux

Download `N64-Video-Converter-x86_64.AppImage` from the
[latest release](https://github.com/luther349-maker/n64-video-converter/releases/latest),
then run it:

```sh
chmod +x N64-Video-Converter-x86_64.AppImage
./N64-Video-Converter-x86_64.AppImage
```

The AppImage is fully self-contained: Python, GTK 4, FFmpeg, fonts and the
libdragon toolchain are already inside it.

If your system blocks FUSE, use:

```sh
APPIMAGE_EXTRACT_AND_RUN=1 ./N64-Video-Converter-x86_64.AppImage
```

Pick a video (or drag it onto the window), adjust the settings, and click
**Convert to ROM**. Use the log to see exactly which profile was chosen and why.

### Headless / scripted use

The same engine is available without GTK:

```sh
./N64-Video-Converter-x86_64.AppImage --cli \
  --source ~/Videos/movie.mp4 \
  --output ~/Videos/movie.z64 \
  --title "My Movie"
```

Useful flags: `--quality Balanced`, `--audio 'Mono (smallest)'`, `--seek 10`,
`--decode-ahead 8`, `--threads 8`.

## Speed

- Profile measurements run concurrently (up to 4 short encodes at once).
- **Encode threads** controls how many threads FFmpeg/x264 uses for the real
  encode. `0` (default) lets x264 auto-detect the core count; set `4`/`8` if you
  want to cap CPU usage. The full movie is still encoded as one stream, because
  splitting an H.264 stream into independent chunks would break decoder state
  and A/V sync — the x264 encoder itself is multithreaded.

## Requirements

- **Windows 10/11 x86_64:** the bundled zip is self-contained; no extra software
  is needed.
- **Linux x86_64:** a working display server (X11 or Wayland), plus FUSE for
  direct AppImage mounting (or set `APPIMAGE_EXTRACT_AND_RUN=1`).

Everything else is bundled in both builds. The Linux build only assumes the
Linux kernel and glibc ABI, as with virtually all AppImages.

## Building from source

You only need this if you want to rebuild the packages yourself. The downloads
in the releases are already built.

### Linux — build the AppImage

You need Python with GTK 4/PyGObject, FFmpeg, GNU make, and a libdragon preview
install. By default the script looks for libdragon in `~/.local/opt/libdragon`.

From the repository folder, run:

```sh
./build_appimage.sh
```

You'll find the finished app at:

```text
dist/N64-Video-Converter-x86_64.AppImage
```

The script downloads its AppImage packaging tool if needed, then bundles
Python, GTK, FFmpeg, fonts, and libdragon into one file. If libdragon lives
somewhere else, set `N64_INST` before running the script.

### Windows — build the zip

Install MSYS2, then open its **UCRT64** terminal — not Command Prompt or
PowerShell. From the repository folder, run:

```sh
bash build_windows.sh
```

You'll find the finished zip at:

```text
dist/windows/N64-Video-Converter-Windows-x86_64.zip
```

The script sets up what it needs inside that MSYS2 terminal, downloads the
Windows libdragon toolchain, builds the preview SDK, and makes the two Windows
launchers. Only the small runtime the app needs goes into the zip; the build
tools stay on your machine.

If you don't want to install MSYS2, push a `v*` tag or run the
**Build Windows bundle** workflow on GitHub. CI builds the same zip for you.

## Generated ROM controls

| Button | Action |
| --- | --- |
| START | Pause / resume (audio resumes at the same position) |
| A / B | Step one frame forward / backward |
| D-pad Left / Right | Seek -10 s / +10 s |
| D-pad Up / Down | Seek +60 s / -60 s |
| L / R | Volume down / up |
| Z | Toggle the OSD (it also auto-hides after ~3 s) |
| C-Up | Stop playback |

## Compatibility

Generated ROMs are libdragon homebrew and require the Expansion Pak.

**Known working emulators:**

- Ares
- Gopher64
- Simple64

Libdragon homebrew ROMs are not compatible with emulators that use dynamic
recompilers — for example, RetroArch with the Mupen64 core. If an emulator falls
into that category, commercial games may work while these ROMs do not.

Real hardware should also work with a compatible flash cart and an Expansion
Pak installed.

## Credits

- The GTK4 GUI and conversion pipeline were built with **[OpenCode](https://opencode.ai/)**
  (model: **Big Pickle**).
- This app stands on the excellent work of the **[libdragon](https://github.com/libdragonhub/libdragon)**
  contributors — especially the preview H.264 codec, audio mixer, DFS filesystem,
  and `fmv_play()`, which keeps picture and sound synced to the audio clock.
