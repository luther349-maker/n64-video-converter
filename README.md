# N64 Video ROM Converter

A small GTK4 desktop app that turns **any video file** into a bootable Nintendo
64 ROM using libdragon's preview APIs — the same pipeline we used for
`bunny-n64`, but automatic.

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

## Run (self-contained AppImage)

The AppImage is the finished, portable app. It contains Python, GTK 4,
PyGObject, FFmpeg, fonts, and the full libdragon preview toolchain — no separate
installation is needed. The built AppImage is a release artifact and is not
committed to this source repository; build it once from source:

```sh
./build_appimage.sh
chmod +x dist/N64-Video-Converter-x86_64.AppImage
./dist/N64-Video-Converter-x86_64.AppImage
```

If your system blocks FUSE, use:

```sh
APPIMAGE_EXTRACT_AND_RUN=1 ./dist/N64-Video-Converter-x86_64.AppImage
```

Pick a video (or drag it onto the window), adjust the settings, and click
**Convert to ROM**. Use the log to see exactly which profile was chosen and why.

To rebuild the AppImage after changing `n64_video_app.py`:

```sh
./build_appimage.sh
```

### Headless / scripted use

The same engine is available without GTK, inside the AppImage:

```sh
./dist/N64-Video-Converter-x86_64.AppImage --cli \
  --source ~/Videos/movie.mp4 \
  --output ~/Videos/movie.z64 \
  --title "My Movie"
```

For development from the source tree, `./launch.sh --cli ...` still works too.

Useful flags: `--quality Balanced`, `--audio 'Mono (smallest)'`, `--seek 10`,
`--decode-ahead 8`, `--threads 8`, `--n64-inst /path/to/libdragon`.

## Speed

- Profile measurements run concurrently (up to 4 short encodes at once).
- **Encode threads** controls how many threads FFmpeg/x264 uses for the real
  encode. `0` (default) lets x264 auto-detect the core count; set `4`/`8` if you
  want to cap CPU usage. The full movie is still encoded as one stream, because
  splitting an H.264 stream into independent chunks would break decoder state
  and A/V sync — the x264 encoder itself is multithreaded.

## Requirements

### Running the AppImage
- x86_64 Linux with a working display server (X11 or Wayland).
- FUSE for direct AppImage mounting, or set `APPIMAGE_EXTRACT_AND_RUN=1`.

Everything else is bundled. The only host assumptions are the Linux kernel and
glibc ABI, as with virtually all AppImages.

### Rebuilding / running from source
- Python 3.14 with PyGObject (`gi`) and GTK 4.
- `ffmpeg` / `ffprobe` in `PATH`.
- libdragon preview toolchain at `~/.local/opt/libdragon` (override with
  `LIBDRAGON_SRC`, `N64_INST`, or `--n64-inst`).
- `appimagetool` (downloaded automatically by `build_appimage.sh`).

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

Run with Ares, Gopher64, or a flashcart with an Expansion Pak installed.
