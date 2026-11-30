#!/usr/bin/env python3
"""Convert a video into a bootable 64 MB Nintendo 64 ROM.

The app encodes H.264 video and ULC audio with libdragon's preview tools, then
builds a small player around fmv_play(). Audio is the master clock, so picture
and sound stay synced. Several quality levels are measured in parallel and the
best one that fits a 64 MB ROM is used.

A --cli mode runs the same conversion engine without opening the GUI.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gio", "2.0")
    from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

    GTK_AVAILABLE = True
    GTK_IMPORT_ERROR: Exception | None = None
except (ImportError, ValueError) as exc:
    # --cli does not need a display or PyGObject; keep the engine importable.
    GTK_AVAILABLE = False
    GTK_IMPORT_ERROR = exc
    Gdk = Gio = GLib = Gtk = None  # type: ignore[assignment]

IS_WINDOWS = os.name == "nt"

# ---------------------------------------------------------------------------
# Constants and data types
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    default_root = (
        Path(os.environ.get("LOCALAPPDATA") or Path.home())
        / "N64VideoConverter"
        / "libdragon"
    )
else:
    default_root = Path.home() / ".local/opt/libdragon"
DEFAULT_N64_INST = os.environ.get("N64_INST", str(default_root))
MIB = 1024 * 1024
ROM_LIMIT_MB = 64
ROM_LIMIT = ROM_LIMIT_MB * MIB
ROM_OVERHEAD = int(1.5 * MIB)  # ELF, DFS headers, padding, and a safety margin
SAMPLE_SECONDS = 20.0


def make_path(path: str | Path) -> str:
    """Return a path safe to embed in a GNU make file on either platform."""
    text = str(path)
    if IS_WINDOWS:
        # Short (8.3) names keep the generated Makefile working even when the
        # bundle lives under a path containing spaces.
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetShortPathNameW(text, buffer, len(buffer))
            if length:
                text = buffer.value
        except (AttributeError, OSError):
            pass
    return text.replace("\\", "/")


def libdragon_tool(n64_inst: str | Path, name: str) -> Path:
    """Find a libdragon host tool, allowing for the Windows .exe suffix."""
    base = Path(n64_inst) / "bin" / name
    candidates = [base]
    if IS_WINDOWS and not name.lower().endswith(".exe"):
        candidates.append(base.with_name(name + ".exe"))
    return next((candidate for candidate in candidates if candidate.is_file()), base)


AUTO_QUALITY = "Auto (fit ROM size)"
AUTO_AUDIO = "From profile"
AUDIO_MONO = "Mono (smallest)"
AUDIO_STEREO = "Stereo (best)"


@dataclass(frozen=True)
class Profile:
    """One H.264 + ULC encode setting."""

    name: str
    width: int
    fps: int
    quality: int
    channels: int
    audio_kbps: int
    ffmpeg_opts: tuple[str, ...] = ()


# Best-looking first. The engine walks down this list until a conversion fits.
PROFILES = (
    Profile("High", 320, 24, 85, 2, 96),
    Profile("Quality", 320, 24, 75, 2, 64),
    Profile("Balanced", 320, 24, 70, 2, 48),
    Profile("Compact", 288, 20, 60, 1, 32),
    Profile("Small", 256, 16, 45, 1, 24),
    Profile("Tiny", 192, 12, 30, 1, 20),
    Profile(
        "Emergency",
        160,
        8,
        0,
        1,
        16,
        ("-crf", "42", "-maxrate", "64k", "-bufsize", "32k"),
    ),
)


@dataclass
class ConvertConfig:
    source: str
    output: str
    title: str
    seek_seconds: float
    decode_ahead: int
    threads: int  # 0 lets FFmpeg/x264 choose
    quality: str
    audio_mode: str


@dataclass
class VideoInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool


class Cancelled(Exception):
    """Raised when the user cancels a conversion."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def fmt_duration(seconds: float) -> str:
    """Format seconds as 12.3s, 4:05, or 1:02:03."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def safe_title(text: str) -> str:
    """N64 ROM titles are 20 ASCII bytes and must survive Make parsing."""
    text = re.sub(r"[^A-Za-z0-9 _()'-]", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return (text or "N64 Movie")[:20]


def parse_rate(value: str | None) -> float:
    """Convert an ffprobe fraction such as '24000/1001' to FPS."""
    if not value:
        return 0.0
    try:
        numerator, denominator = value.split("/", 1)
        denominator_value = float(denominator)
        return float(numerator) / denominator_value if denominator_value else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe_video(path: str | Path) -> VideoInfo:
    """Read duration, frame rate, size, and audio presence with ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe was not found. Install FFmpeg to use this app.")

    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration,nb_frames",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise RuntimeError(f"ffprobe could not read that video: {detail}") from exc

    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    if not videos:
        raise RuntimeError("The selected file has no video stream.")

    video = videos[0]
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        frames = float(video.get("nb_frames") or 0)
        rate = parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        if frames > 0 and rate > 0:
            duration = frames / rate
    if duration <= 0:
        raise RuntimeError("Could not determine the video duration.")

    fps = (
        parse_rate(video.get("avg_frame_rate"))
        or parse_rate(video.get("r_frame_rate"))
        or 24.0
    )
    return VideoInfo(
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=fps,
        has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
    )


def make_analysis_clip(source: str | Path, output: str | Path, has_audio: bool) -> None:
    """Create a short, seekable sample so quality estimates are comparable."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg was not found. Install FFmpeg to use this app.")

    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-t",
        str(SAMPLE_SECONDS),
        "-map",
        "0:v:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
    ]
    if has_audio:
        command += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "64k", "-ac", "2"]
    command.append(str(output))

    try:
        subprocess.run(
            command, check=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise RuntimeError(f"Could not prepare the analysis clip: {detail}") from exc


def asset_size(directory: str | Path, stem: str) -> int:
    """Total size of the H.264, WAV64, and seek files for one encode."""
    total = 0
    for extension in (".h264", ".wav64", ".seek"):
        path = Path(directory) / f"{stem}{extension}"
        if path.is_file():
            total += path.stat().st_size
    return total


def build_videoconv_command(
    input_path: str | Path,
    output_dir: str | Path,
    profile: Profile,
    seek_seconds: float,
    has_audio: bool,
    n64_inst: str,
    *,
    quick: bool,
    show_progress: bool,
    threads: int = 0,
) -> list[str]:
    """Build the videoconv64 command for one quality level."""
    tool = libdragon_tool(n64_inst, "videoconv64")
    if not tool.is_file():
        raise RuntimeError(f"videoconv64 was not found at {tool}. Check the libdragon install.")

    command = [str(tool), "-o", str(output_dir)]
    if not show_progress:
        command.append("--no-progress")
    if quick:
        command.append("--quick")
    command += [
        "--codec",
        "h264",
        "--width",
        str(profile.width),
        "--fps",
        str(profile.fps),
        "--quality",
        str(profile.quality),
        "--seek",
        str(seek_seconds),
        "--audio-parms",
        f"44100,{profile.channels}",
        "--audio-compress",
        f"ulc,mode=abr,bitrate={profile.audio_kbps}",
    ]

    extra_options = list(profile.ffmpeg_opts)
    if threads > 0:
        extra_options += ["-threads", str(threads)]
    if extra_options:
        # videoconv64 tokenizes this single argument itself.
        command += ["--ffmpeg-opts", " ".join(extra_options)]
    if not has_audio:
        command.append("--no-audio")
    command.append(str(input_path))
    return command


# ---------------------------------------------------------------------------
# Generated ROM sources
# ---------------------------------------------------------------------------

MAIN_C_TEMPLATE = r"""#include <libdragon.h>

#ifndef DECODE_AHEAD_PICS
#define DECODE_AHEAD_PICS 8
#endif

#define MOVIE_FILE   "rom:/movie.h264"
#define AUDIO_HZ     44100
#define AUDIO_CH     0        /* stereo ULC uses this channel and AUDIO_CH + 1 */
#define FONT_ID      10
#define VOLUME_STEP  0.1f
#define OSD_HOLD_SEC 3.0f

typedef struct {
    bool paused;
    int osd_timeout;
    float paused_at;
    float volume;
    float fps;
} player_t;

static int osd_hold_frames(player_t *state)
{
    return (int)(OSD_HOLD_SEC * (state->fps > 0.0f ? state->fps : 24.0f));
}

static void draw_osd(player_t *state, int frame_idx, float time_sec)
{
    if (state->osd_timeout <= 0) return;

    int width = display_get_width();
    int height = display_get_height();

    rdpq_set_mode_fill(RGBA32(0, 0, 0, 255));
    rdpq_fill_rectangle(8, height - 92, 316, height - 8);
    rdpq_text_printf(NULL, FONT_ID, 16, height - 84, "START pause   A/B step frame");
    rdpq_text_printf(NULL, FONT_ID, 16, height - 68, "D-pad L/R: 10s   U/D: 60s");
    rdpq_text_printf(NULL, FONT_ID, 16, height - 52, "L/R volume %3d%%   Z toggle OSD",
        (int)(state->volume * 100));
    rdpq_text_printf(NULL, FONT_ID, 16, height - 36, "C-Up stop   %02d:%02d   frame %d",
        (int)(time_sec / 60), (int)time_sec % 60, frame_idx);

    if (state->paused) {
        rdpq_fill_rectangle(width - 78, 8, width - 8, 32);
        rdpq_text_printf(NULL, FONT_ID, width - 70, 12, "PAUSED");
    }
}

static void set_volume(player_t *state)
{
    mixer_ch_set_vol(AUDIO_CH,     state->volume, state->volume);
    mixer_ch_set_vol(AUDIO_CH + 1, state->volume, state->volume);
}

static void osd_callback(void *context, int frame_idx, float time_sec, fmv_control_t *control)
{
    player_t *state = context;

    if (state->fps <= 0.0f && control->video)
        state->fps = video_get_info(control->video).framerate;

    if (state->osd_timeout > 0)
        state->osd_timeout--;

    joypad_poll();
    joypad_buttons_t btn = joypad_get_buttons_pressed(JOYPAD_PORT_1);

    if (btn.raw) {
        if (btn.z)
            state->osd_timeout = (state->osd_timeout > 0) ? 0 : osd_hold_frames(state);
        else
            state->osd_timeout = osd_hold_frames(state);
    }

    if (btn.l || btn.r) {
        state->volume += btn.r ? VOLUME_STEP : -VOLUME_STEP;
        if (state->volume < 0.0f) state->volume = 0.0f;
        if (state->volume > 1.0f) state->volume = 1.0f;
        set_volume(state);
    }

    if (btn.start) {
        if (state->paused) {
            if (control->audio) {
                mixer_ch_play(AUDIO_CH, &control->audio->wave);
                wav64_seek(control->audio, AUDIO_CH, state->paused_at);
                set_volume(state);
            }
            state->paused = false;
            control->pause(control, false);
        } else {
            state->paused_at = time_sec;
            if (control->audio)
                mixer_ch_stop(AUDIO_CH);
            state->paused = true;
            control->pause(control, true);
        }
    }

    if (btn.c_up)
        control->stop(control);

    float seek_delta = 0.0f;
    if (btn.d_left)  seek_delta -= 10.0f;
    if (btn.d_right) seek_delta += 10.0f;
    if (btn.d_down)  seek_delta -= 60.0f;
    if (btn.d_up)    seek_delta += 60.0f;
    if (seek_delta != 0.0f) {
        float target = control->seek_time(control, time_sec + seek_delta, false);
        if (target >= 0.0f && state->paused)
            state->paused_at = target;
    }

    if (state->paused && (btn.a || btn.b)) {
        int target = frame_idx + (btn.a ? 1 : -1);
        int actual = control->seek_frame(control, target, true);
        if (actual >= 0 && state->fps > 0.0f)
            state->paused_at = (float)actual / state->fps;
    }

    draw_osd(state, frame_idx, time_sec);
}

int main(void)
{
    player_t player = {
        .osd_timeout = (int)(OSD_HOLD_SEC * 24.0f),
        .volume = 1.0f,
    };

    joypad_init();

    dfs_init(DFS_DEFAULT_LOCATION);
    rdpq_init();
    yuv_init();

    wav64_init_compression(2);  /* ULC */
    audio_init(AUDIO_HZ, 8);
    mixer_init(8);
    set_volume(&player);

    rdpq_font_t *font = rdpq_font_load_builtin(FONT_BUILTIN_DEBUG_MONO);
    rdpq_text_register_font(FONT_ID, font);

    video_register_codec(&h264_codec);

    FILE *movie = fopen(MOVIE_FILE, "rb");
    assertf(movie, "Cannot open %s\n", MOVIE_FILE);
    fclose(movie);

    fmv_play(MOVIE_FILE, &(fmv_parms_t){
        .audio_mixer_channel = AUDIO_CH,
        .decode_ahead_pics = DECODE_AHEAD_PICS,
        .disable_frame_skipping = false,
        .osd_callback = osd_callback,
        .osd_ctx = &player,
    });

    return 0;
}
"""


MAKEFILE_TEMPLATE = """# Generated by N64 Video Converter.
# Set unconditionally: the engine's N64_INST environment variable points at
# the real SDK, while this one may be a short link inside the project folder.
N64_INST := @N64_INST@

BUILD_DIR = build
LIBDRAGON_PREVIEW = 2
include $(N64_INST)/include/n64.mk

DECODE_AHEAD_PICS = @DECODE@
CFLAGS += -DDECODE_AHEAD_PICS=$(DECODE_AHEAD_PICS)

DFS_FILES = @DFS@
SOURCES   = main.c

all: movie.z64

movie.z64: N64_ROM_TITLE = "@TITLE@"
movie.z64: N64_ROM_CATEGORY = N
movie.z64: N64_ROM_EXPANSIONPAK = required
movie.z64: $(BUILD_DIR)/movie.dfs

$(BUILD_DIR)/movie.elf: $(SOURCES:%.c=$(BUILD_DIR)/%.o)

$(BUILD_DIR)/movie.dfs: $(DFS_FILES)
\t@echo "    [DFS] $@"
\t$(N64_MKDFS) "$@" filesystem >/dev/null

clean:
\trm -rf $(BUILD_DIR) movie.z64 movie.v64 movie.z64.sym

-include $(wildcard $(BUILD_DIR)/*.d)

.PHONY: all clean
"""


# ---------------------------------------------------------------------------
# Conversion engine
# ---------------------------------------------------------------------------


class Engine:
    """Runs the conversion pipeline and reports friendly progress."""

    def __init__(self, n64_inst: str, hooks: dict):
        self.n64_inst = str(n64_inst)
        self.hooks = hooks
        self.env = os.environ.copy()
        self.env["N64_INST"] = self.n64_inst
        self.running: set[subprocess.Popen] = set()
        self.process_lock = threading.Lock()
        self.output_lock = threading.Lock()
        self.progress_lock = threading.Lock()
        self.last_percent: dict[str, int] = {}

    def _message(self, text: str) -> None:
        with self.output_lock:
            self.hooks.get("message", lambda _text: None)(text)

    def _status(self, text: str) -> None:
        with self.output_lock:
            self.hooks.get("status", lambda _text: None)(text)

    def _progress(self, fraction: float) -> None:
        self.hooks.get("progress", lambda _value: None)(max(0.0, min(1.0, fraction)))

    def _pulse(self) -> None:
        hook = self.hooks.get("pulse")
        if hook:
            hook()

    def _cancelled(self) -> bool:
        hook = self.hooks.get("cancelled")
        return bool(hook() if hook else False)

    def _error(self, title: str, message: str) -> None:
        hook = self.hooks.get("error")
        if hook:
            hook(title, message)
        else:
            self._message(f"{title}: {message}\n")

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if IS_WINDOWS:
            # taskkill /T also stops grandchildren such as ffmpeg and the
            # compiler processes started by make.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
            except OSError:
                try:
                    process.terminate()
                except OSError:
                    pass
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def cancel_all(self) -> None:
        """Stop every child process when the user presses Cancel."""
        with self.process_lock:
            processes = list(self.running)
        for process in processes:
            self._terminate(process)

    def _handle_output(
        self,
        line: str,
        *,
        show_progress: bool,
        label: str,
        captured: list[str],
    ) -> None:
        """Report new encoder percentages; keep other output for errors only."""
        match = re.search(r"(\d+(?:\.\d+)?)%", line) if show_progress else None
        if match and ("[" in line or "ETA" in line):
            percent = int(round(float(match.group(1))))
            with self.progress_lock:
                if 1 <= percent > self.last_percent.get(label, 0):
                    self.last_percent[label] = percent
                    self._status(f"{label}: {percent}%")
                    self._progress(percent / 100.0)
                    return

        captured.append(line)

    def run_cmd(
        self,
        command: list[str | Path],
        *,
        cwd: str | Path,
        label: str,
        show_progress: bool = False,
    ) -> None:
        """Run a child process, tracking progress and supporting cancellation."""
        if self._cancelled():
            raise Cancelled()

        popen_flags: dict[str, object] = {}
        if IS_WINDOWS:
            popen_flags["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_flags["start_new_session"] = True
        process = subprocess.Popen(
            [str(part) for part in command],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self.env,
            **popen_flags,
        )
        with self.process_lock:
            self.running.add(process)

        captured: list[str] = []
        partial = ""
        try:
            assert process.stdout is not None
            while True:
                char = process.stdout.read(1)
                if not char:
                    break
                if char in "\r\n":
                    if partial.strip():
                        self._handle_output(
                            partial.strip(),
                            show_progress=show_progress,
                            label=label,
                            captured=captured,
                        )
                    partial = ""
                else:
                    partial += char
                if self._cancelled():
                    raise Cancelled()
            if partial.strip():
                self._handle_output(
                    partial.strip(),
                    show_progress=show_progress,
                    label=label,
                    captured=captured,
                )
            return_code = process.wait()
        except BaseException:
            self._terminate(process)
            process.wait()
            raise
        finally:
            with self.process_lock:
                self.running.discard(process)

        if return_code != 0:
            detail = "\n".join(captured[-10:])
            raise RuntimeError(f"{label} failed" + (f":\n{detail}" if detail else ""))

    def candidate_profiles(self, cfg: ConvertConfig) -> tuple[list[Profile], int]:
        """Apply the audio override and return profiles with a starting index."""
        profiles = [replace(profile) for profile in PROFILES]
        if cfg.audio_mode == AUDIO_MONO:
            profiles = [
                replace(profile, channels=1, audio_kbps=min(profile.audio_kbps, 32))
                for profile in profiles
            ]
        elif cfg.audio_mode == AUDIO_STEREO:
            profiles = [
                replace(profile, channels=2, audio_kbps=max(profile.audio_kbps, 48))
                for profile in profiles
            ]

        if cfg.quality == AUTO_QUALITY:
            return profiles, 0
        start = next(
            (index for index, profile in enumerate(profiles) if profile.name == cfg.quality),
            0,
        )
        return profiles, start

    def write_project(self, work: Path, cfg: ConvertConfig, has_audio: bool) -> None:
        """Write the generated player source and Makefile."""
        n64_inst = self.n64_inst
        if any(char.isspace() for char in n64_inst):
            # make splits unescaped whitespace in `include` lines, and
            # libdragon's link rule turns -L paths into -Wl,-L... arguments
            # where shell escaping cannot help. A short link in the temporary
            # project keeps every generated path free of whitespace.
            link = work / "n64inst"
            try:
                link.symlink_to(n64_inst, target_is_directory=True)
                n64_inst = str(link)
            except (OSError, NotImplementedError, ValueError):
                pass
        (work / "main.c").write_text(
            MAIN_C_TEMPLATE.replace("@DECODE@", str(cfg.decode_ahead)),
            encoding="utf-8",
            newline="\n",
        )

        extensions = [".h264"]
        if has_audio:
            extensions.append(".wav64")
        extensions.append(".seek")
        dfs_files = " ".join(f"filesystem/movie{extension}" for extension in extensions)

        makefile = (
            MAKEFILE_TEMPLATE.replace("@N64_INST@", make_path(n64_inst))
            .replace("@TITLE@", safe_title(cfg.title))
            .replace("@DECODE@", str(cfg.decode_ahead))
            .replace("@DFS@", dfs_files)
        )
        (work / "Makefile").write_text(makefile, encoding="utf-8", newline="\n")

    def too_long(self, info: VideoInfo, budget: int, smallest_rate: float) -> None:
        """Explain that the video cannot fit even at minimum quality."""
        max_seconds = budget / smallest_rate if smallest_rate > 0 else 0.0
        estimate = smallest_rate * info.duration
        message = (
            f"This video is too long for a {ROM_LIMIT_MB} MB N64 ROM.\n\n"
            f"Duration: {fmt_duration(info.duration)}\n"
            f"Smallest estimate: {estimate / MIB:.1f} MiB of game data\n"
            f"Space available: {budget / MIB:.1f} MiB\n\n"
            f"At minimum settings, a {ROM_LIMIT_MB} MB ROM holds about "
            f"{fmt_duration(max_seconds)}. Trim the video and try again."
        )
        self._message(message + "\n")
        self._error("Video is too long", message)
        self._status("Video too long for a 64 MB ROM")

    def convert(self, cfg: ConvertConfig) -> bool:
        work = Path(tempfile.mkdtemp(prefix="n64conv-"))
        try:
            Path(cfg.output).parent.mkdir(parents=True, exist_ok=True)
            profiles, start = self.candidate_profiles(cfg)
            budget = ROM_LIMIT - ROM_OVERHEAD

            self._status("Reading video details...")
            info = probe_video(cfg.source)
            self._message(
                f"Source: {fmt_duration(info.duration)}, {info.width}x{info.height}, "
                f"{info.fps:.2f} fps, {'audio' if info.has_audio else 'no audio'}\n"
            )
            self._message(f"Space for game data: {budget / MIB:.1f} MiB\n")

            self._status("Preparing a short analysis clip...")
            sample = work / "sample.mp4"
            make_analysis_clip(cfg.source, sample, info.has_audio)
            sample_duration = probe_video(sample).duration

            candidates = list(range(start, len(profiles)))
            workers = min(len(candidates), max(1, min(4, os.cpu_count() or 4)))
            self._status(
                f"Checking {len(candidates)} quality levels "
                f"({workers} at once, {cfg.threads or 'auto'} encode threads)..."
            )
            measured: dict[int, tuple[float, int]] = {}

            def measure(index: int) -> tuple[int, float, int]:
                profile = profiles[index]
                estimate_dir = work / f"estimate-{index}"
                estimate_dir.mkdir(exist_ok=True)
                command = build_videoconv_command(
                    sample,
                    estimate_dir,
                    profile,
                    cfg.seek_seconds,
                    info.has_audio,
                    self.n64_inst,
                    quick=True,
                    show_progress=False,
                    threads=cfg.threads,
                )
                self.run_cmd(command, cwd=work, label=f"estimate {profile.name}")
                sample_bytes = asset_size(estimate_dir, "sample")
                return index, sample_bytes / sample_duration, sample_bytes

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(measure, index): index for index in candidates}
                for future in as_completed(futures):
                    if self._cancelled():
                        self.cancel_all()
                        raise Cancelled()

                    index = futures[future]
                    try:
                        measured_index, rate, sample_bytes = future.result()
                    except Cancelled:
                        raise
                    except Exception:
                        continue  # Try a smaller quality level instead.

                    measured[measured_index] = (rate, sample_bytes)
                    estimated_size = rate * info.duration
                    self._message(
                        f"  {profiles[index].name:<10} about {estimated_size / MIB:.2f} MiB\n"
                    )
                    self._pulse()

            chosen = next(
                (
                    index
                    for index in candidates
                    if index in measured and measured[index][0] * info.duration <= budget
                ),
                None,
            )
            if chosen is None:
                if not measured:
                    raise RuntimeError("No quality level could be measured.")
                self.too_long(info, budget, min(rate for rate, _size in measured.values()))
                return False

            profile = profiles[chosen]
            estimated_size = measured[chosen][0] * info.duration / MIB
            self._message(f"Using {profile.name} (about {estimated_size:.2f} MiB)\n")

            filesystem = work / "filesystem"
            movie_link = work / "movie.mp4"
            if not movie_link.exists():
                try:
                    os.symlink(str(Path(cfg.source).resolve()), movie_link)
                except (OSError, NotImplementedError):
                    # Windows file symlinks normally need Developer Mode or
                    # elevation; a plain copy works everywhere.
                    shutil.copy2(cfg.source, movie_link)

            index = chosen
            while True:
                if self._cancelled():
                    raise Cancelled()

                profile = profiles[index]
                self._progress(0.0)
                self._status(f"Encoding with {profile.name}...")
                shutil.rmtree(filesystem, ignore_errors=True)
                filesystem.mkdir(parents=True, exist_ok=True)

                command = build_videoconv_command(
                    movie_link,
                    filesystem,
                    profile,
                    cfg.seek_seconds,
                    info.has_audio,
                    self.n64_inst,
                    quick=False,
                    show_progress=True,
                    threads=cfg.threads,
                )
                try:
                    self.run_cmd(
                        command,
                        cwd=work,
                        label=f"encode {profile.name}",
                        show_progress=True,
                    )
                except Cancelled:
                    raise
                except Exception:
                    if index == len(profiles) - 1:
                        raise
                    index += 1
                    continue

                encoded_size = asset_size(filesystem, "movie")
                self._message(f"Encoded with {profile.name}: {encoded_size / MIB:.2f} MiB\n")
                if encoded_size <= budget:
                    break
                if index == len(profiles) - 1:
                    self.too_long(info, budget, encoded_size / info.duration)
                    return False
                self._message(f"Too large; trying {profiles[index + 1].name} instead.\n")
                index += 1

            self.write_project(work, cfg, info.has_audio)
            self._status("Building ROM...")
            self._progress(0.92)
            jobs = min(8, os.cpu_count() or 2)
            make = shutil.which("make") or shutil.which("mingw32-make") or "make"
            self.run_cmd([make, "-j", str(jobs), "movie.z64"], cwd=work, label="ROM build")

            rom = work / "movie.z64"
            rom_size = rom.stat().st_size
            if rom_size > ROM_LIMIT:
                self.too_long(info, budget, rom_size / info.duration)
                return False

            partial = Path(str(cfg.output) + ".part")
            shutil.copy2(rom, partial)
            os.replace(partial, cfg.output)

            self._progress(1.0)
            output_name = Path(cfg.output).name
            self._status(f"Done - {output_name}, {rom_size / MIB:.2f} MiB, {profile.name}")
            self._message(f"Saved {output_name} ({rom_size / MIB:.2f} MiB, {profile.name})\n")
            return True

        except Cancelled:
            self._status("Cancelled")
            self._message("Conversion cancelled.\n")
            return False
        except Exception as exc:
            self._status("Conversion failed")
            self._message(f"Conversion failed: {exc}\n")
            self._error("Conversion failed", str(exc))
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# GTK interface
# ---------------------------------------------------------------------------


class ConverterWindow(Gtk.ApplicationWindow if GTK_AVAILABLE else object):
    def __init__(self, application=None, n64_inst: str = DEFAULT_N64_INST, **kwargs):
        super().__init__(application=application, **kwargs)
        self.n64_inst = n64_inst
        self.destroyed = False
        self.source: str | None = None
        self.engine: Engine | None = None
        self.cancel_event = threading.Event()
        self.output_user_edited = False
        self.updating_output = False

        self.set_title("N64 Video ROM Converter")
        self.set_default_size(900, 780)
        self.connect("close-request", self.on_close_request)

        self.build_ui()
        target = Gtk.DropTarget.new(Gio.File.__gtype__, Gdk.DragAction.COPY)
        target.connect("drop", self.on_drop)
        self.add_controller(target)

    # -- Interface construction --------------------------------------------

    def build_ui(self) -> None:
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        title = Gtk.Label(label="N64 Video ROM Converter")
        title.add_css_class("title")
        header.set_title_widget(title)
        self.set_titlebar(header)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(14)
        root.set_margin_bottom(14)
        root.set_margin_start(16)
        root.set_margin_end(16)
        self.set_child(root)

        root.append(self.build_source_section())
        root.append(self.build_settings_section())
        root.append(self.build_convert_section())

    def build_source_section(self) -> Gtk.Frame:
        frame = Gtk.Frame(label="1. Source video")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.set_box_margins(box)

        choose_button = Gtk.Button(label="Choose video...")
        choose_button.connect("clicked", self.on_choose_source)

        self.source_label = Gtk.Label(
            label="No video selected. You can also drag a file here."
        )
        self.source_label.set_halign(Gtk.Align.START)
        self.source_label.set_hexpand(True)
        self.source_label.set_wrap(True)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.append(choose_button)
        row.append(self.source_label)
        box.append(row)
        frame.set_child(box)
        return frame

    def build_settings_section(self) -> Gtk.Frame:
        frame = Gtk.Frame(label="2. ROM settings")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.set_box_margins(box)

        grid = Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(8)
        box.append(grid)

        self.output_entry = Gtk.Entry()
        self.output_entry.set_hexpand(True)
        self.output_entry.set_text(str(Path.home() / "movie.z64"))
        self.output_entry.connect("changed", self.on_output_changed)
        browse_button = Gtk.Button(label="Browse...")
        browse_button.connect("clicked", self.on_choose_output)
        output_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        output_row.append(self.output_entry)
        output_row.append(browse_button)
        self.add_setting_row(grid, 0, "ROM output:", output_row)

        self.title_entry = Gtk.Entry()
        self.title_entry.set_hexpand(True)
        self.title_entry.set_text("N64 Movie")
        self.title_entry.set_max_length(20)
        self.add_setting_row(grid, 1, "ROM title:", self.title_entry)

        self.quality_dropdown = self.make_dropdown(
            [AUTO_QUALITY] + [profile.name for profile in PROFILES]
        )
        quality_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        quality_row.append(self.quality_dropdown)
        quality_hint = Gtk.Label(label="Smaller levels are tried as needed")
        quality_hint.add_css_class("dim-label")
        quality_row.append(quality_hint)
        self.add_setting_row(grid, 2, "Starting quality:", quality_row)

        self.audio_dropdown = self.make_dropdown(
            [AUTO_AUDIO, AUDIO_MONO, AUDIO_STEREO]
        )
        self.add_setting_row(grid, 3, "Audio:", self.audio_dropdown)

        self.seek_spin = self.make_spin(1, 30, 1, 5)
        seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        seek_row.append(self.seek_spin)
        seek_hint = Gtk.Label(label="seconds between seek points")
        seek_hint.add_css_class("dim-label")
        seek_row.append(seek_hint)
        self.add_setting_row(grid, 4, "Seek points:", seek_row)

        self.decode_spin = self.make_spin(4, 16, 1, 12)
        self.add_setting_row(grid, 5, "Decode-ahead frames:", self.decode_spin)

        self.threads_spin = self.make_spin(0, 16, 1, 0)
        threads_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        threads_row.append(self.threads_spin)
        threads_hint = Gtk.Label(label="0 = automatic")
        threads_hint.add_css_class("dim-label")
        threads_row.append(threads_hint)
        self.add_setting_row(grid, 6, "Encode threads:", threads_row)

        controls = Gtk.Label(
            label=(
                "ROM controls: START pause, A/B frame step, D-pad seek, "
                "L/R volume, Z OSD, C-Up stop"
            )
        )
        controls.set_halign(Gtk.Align.START)
        controls.set_wrap(True)
        controls.add_css_class("dim-label")
        box.append(controls)

        frame.set_child(box)
        return frame

    def build_convert_section(self) -> Gtk.Frame:
        frame = Gtk.Frame(label="3. Convert")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.set_box_margins(box)

        self.status_label = Gtk.Label(label="Ready")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_hexpand(True)
        self.status_label.set_wrap(True)
        box.append(self.status_label)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_pulse_step(0.05)
        box.append(self.progress)

        activity_frame = Gtk.Frame(label="Activity")
        self.activity_view = Gtk.TextView()
        self.activity_view.set_editable(False)
        self.activity_view.set_monospace(True)
        self.activity_view.set_wrap_mode(Gtk.WrapMode.WORD)
        self.activity_view.set_size_request(-1, 180)
        scroll = Gtk.ScrolledWindow()
        scroll.set_child(self.activity_view)
        activity_frame.set_child(scroll)
        box.append(activity_frame)

        self.cancel_button = Gtk.Button(label="Cancel")
        self.cancel_button.add_css_class("destructive-action")
        self.cancel_button.set_sensitive(False)
        self.cancel_button.connect("clicked", self.on_cancel)

        self.convert_button = Gtk.Button(label="Convert to ROM")
        self.convert_button.add_css_class("suggested-action")
        self.convert_button.set_sensitive(False)
        self.convert_button.connect("clicked", self.on_convert)

        button_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        button_row.set_halign(Gtk.Align.END)
        button_row.append(self.cancel_button)
        button_row.append(self.convert_button)
        box.append(button_row)

        frame.set_child(box)
        return frame

    @staticmethod
    def set_box_margins(box: Gtk.Box) -> None:
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

    @staticmethod
    def add_setting_row(
        grid: Gtk.Grid, row: int, label_text: str, widget: Gtk.Widget
    ) -> None:
        label = Gtk.Label(label=label_text)
        label.set_halign(Gtk.Align.START)
        label.set_valign(Gtk.Align.CENTER)
        grid.attach(label, 0, row, 1, 1)
        widget.set_hexpand(True)
        grid.attach(widget, 1, row, 1, 1)

    @staticmethod
    def make_dropdown(items: list[str]) -> Gtk.DropDown:
        return Gtk.DropDown.new(Gtk.StringList.new(items), None)

    @staticmethod
    def make_spin(minimum: float, maximum: float, step: float, value: float) -> Gtk.SpinButton:
        spin = Gtk.SpinButton.new_with_range(minimum, maximum, step)
        spin.set_value(value)
        spin.set_digits(0)
        spin.set_size_request(80, -1)
        return spin

    # -- File selection ----------------------------------------------------

    def on_choose_source(self, _button: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Choose a video file", modal=True)
        dialog.set_accept_label("_Open")

        video_filter = Gtk.FileFilter()
        video_filter.set_name("Video files")
        for extension in ("mp4", "mkv", "webm", "avi", "mov", "m4v", "ts", "flv", "wmv"):
            video_filter.add_pattern(f"*.{extension}")
        video_filter.add_mime_type("video/*")

        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(video_filter)
        filters.append(all_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(video_filter)
        dialog.open(self, None, self.on_source_chosen)

    def on_source_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            path = dialog.open_finish(result).get_path()
            if path:
                self.set_source(path)
        except Exception:
            pass  # The dialog was cancelled.

    def on_drop(self, _target: Gtk.DropTarget, value, _x: float, _y: float) -> bool:
        if isinstance(value, Gio.File):
            path = value.get_path()
            if path and Path(path).is_file():
                self.set_source(path)
                return True
        return False

    def set_source(self, path: str) -> None:
        try:
            info = probe_video(path)
        except Exception as exc:
            self.show_error("Cannot read video", str(exc))
            return

        self.source = path
        self.source_label.set_label(
            f"{path}\n{fmt_duration(info.duration)} | {info.width}x{info.height} | "
            f"{info.fps:.2f} fps | {'audio' if info.has_audio else 'no audio'}"
        )
        self.convert_button.set_sensitive(True)
        self.status_label.set_label("Ready to convert")

        source_path = Path(path)
        if not self.output_user_edited:
            self.updating_output = True
            self.output_entry.set_text(str(source_path.with_suffix(".z64")))
            self.updating_output = False
        suggested_title = source_path.stem.replace("_", " ").replace("-", " ")
        self.title_entry.set_text(safe_title(suggested_title))

    def on_output_changed(self, _entry: Gtk.Entry) -> None:
        if not self.updating_output:
            self.output_user_edited = True

    def on_choose_output(self, _button: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Save ROM as", modal=True)
        dialog.set_accept_label("_Save")
        current = self.output_entry.get_text().strip()
        if current:
            dialog.set_initial_file(Gio.File.new_for_path(os.path.abspath(current)))

        rom_filter = Gtk.FileFilter()
        rom_filter.set_name("N64 ROM")
        rom_filter.add_pattern("*.z64")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(rom_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(rom_filter)
        dialog.save(self, None, self.on_output_chosen)

    def on_output_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            path = dialog.save_finish(result).get_path()
            if path:
                self.updating_output = True
                self.output_entry.set_text(path)
                self.updating_output = False
                self.output_user_edited = True
        except Exception:
            pass  # The dialog was cancelled.

    # -- Conversion --------------------------------------------------------

    @staticmethod
    def selected_text(dropdown: Gtk.DropDown) -> str:
        item = dropdown.get_selected_item()
        return item.get_string() if item else ""

    def on_convert(self, _button: Gtk.Button) -> None:
        if not self.source or not Path(self.source).is_file():
            self.show_error("No source video", "Choose a video file first.")
            return

        output = self.output_entry.get_text().strip()
        if not output:
            self.show_error("No output path", "Choose where to save the .z64 ROM.")
            return
        if not output.lower().endswith(".z64"):
            output += ".z64"

        cfg = ConvertConfig(
            source=self.source,
            output=output,
            title=self.title_entry.get_text().strip(),
            seek_seconds=float(self.seek_spin.get_value()),
            decode_ahead=int(self.decode_spin.get_value()),
            threads=int(self.threads_spin.get_value()),
            quality=self.selected_text(self.quality_dropdown) or AUTO_QUALITY,
            audio_mode=self.selected_text(self.audio_dropdown) or AUTO_AUDIO,
        )
        if Path(output).exists():
            self.ask_overwrite(output, lambda: self.start_conversion(cfg))
        else:
            self.start_conversion(cfg)

    def ask_overwrite(self, output: str, action) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=f"Overwrite {output}?",
        )
        dialog.set_secondary_text("The existing ROM will be replaced.")
        dialog.set_default_response(Gtk.ResponseType.YES)

        def on_response(_dialog: Gtk.MessageDialog, answer: int) -> None:
            dialog.destroy()
            if answer == Gtk.ResponseType.YES:
                action()

        dialog.connect("response", on_response)
        dialog.present()

    def start_conversion(self, cfg: ConvertConfig) -> None:
        self.cancel_event = threading.Event()
        self.clear_activity()
        self.append_activity(f"Output: {cfg.output}\n")
        self.set_busy(True)

        self.engine = Engine(
            self.n64_inst,
            {
                "message": lambda text: self.on_ui_thread(self.append_activity, text),
                "status": lambda text: self.on_ui_thread(self.set_status, text),
                "progress": lambda value: self.on_ui_thread(self.progress.set_fraction, value),
                "pulse": lambda: self.on_ui_thread(self.progress.pulse),
                "cancelled": self.cancel_event.is_set,
                "error": lambda title, message: self.on_ui_thread(
                    self.show_error, title, message
                ),
            },
        )

        def worker() -> None:
            try:
                self.engine.convert(cfg)  # type: ignore[union-attr]
            finally:
                self.on_ui_thread(self.set_busy, False)

        threading.Thread(target=worker, daemon=True).start()

    def on_cancel(self, _button: Gtk.Button) -> None:
        self.cancel_event.set()
        if self.engine:
            self.engine.cancel_all()
        self.cancel_button.set_sensitive(False)
        self.status_label.set_label("Cancelling...")

    # -- Interface helpers -------------------------------------------------

    def on_ui_thread(self, function, *args, **kwargs) -> None:
        """Run a callback on GTK's main thread, unless the window is closed."""
        if self.destroyed:
            return

        def callback():
            if not self.destroyed:
                function(*args, **kwargs)
            return False

        GLib.idle_add(callback)

    def set_status(self, text: str) -> None:
        self.status_label.set_label(text)

    def set_busy(self, busy: bool) -> None:
        self.convert_button.set_sensitive(not busy)
        self.cancel_button.set_sensitive(busy)
        if busy:
            self.progress.set_fraction(0.0)

    def clear_activity(self) -> None:
        self.activity_view.get_buffer().set_text("")

    def append_activity(self, text: str) -> None:
        buffer = self.activity_view.get_buffer()
        buffer.insert(buffer.get_end_iter(), text)
        line_count = buffer.get_line_count()
        if line_count > 1200:
            buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(line_count - 1200))
        self.activity_view.scroll_to_iter(buffer.get_end_iter(), 0.0, False, 0.0, 0.0)

    def show_error(self, title: str, message: str) -> None:
        if self.destroyed:
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text=title,
        )
        dialog.set_secondary_text(message)
        dialog.connect("response", lambda *_: dialog.destroy())
        dialog.present()

    def on_close_request(self, _window: Gtk.ApplicationWindow) -> bool:
        self.destroyed = True
        self.cancel_event.set()
        if self.engine:
            self.engine.cancel_all()
        return False


class ConverterApp(Gtk.Application if GTK_AVAILABLE else object):
    def __init__(self, n64_inst: str):
        super().__init__(
            application_id="com.local.n64videorom.converter",
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.n64_inst = n64_inst

    def do_activate(self) -> None:
        window = ConverterWindow(application=self, n64_inst=self.n64_inst)
        self.add_window(window)
        window.present()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", action="store_true", help="Convert without opening the GUI")
    parser.add_argument("--source", help="Input video (for --cli)")
    parser.add_argument("--output", help="Output .z64 ROM (for --cli)")
    parser.add_argument("--title", default="N64 Movie", help="ROM title (for --cli)")
    parser.add_argument("--quality", default=AUTO_QUALITY, help="Starting quality name or Auto")
    parser.add_argument("--audio", default=AUTO_AUDIO, help="From profile / Mono / Stereo")
    parser.add_argument("--seek", type=float, default=5.0, help="Seconds between seek points")
    parser.add_argument("--decode-ahead", type=int, default=12, help="Decoded frames to buffer")
    parser.add_argument("--threads", type=int, default=0, help="FFmpeg/x264 threads (0 = auto)")
    parser.add_argument("--n64-inst", default=DEFAULT_N64_INST, help="libdragon install path")
    args = parser.parse_args()

    if not args.cli and not GTK_AVAILABLE:
        print(f"GTK 4 is required for the GUI: {GTK_IMPORT_ERROR}", file=sys.stderr)
        return 1

    if args.cli:
        if not args.source or not args.output:
            parser.error("--cli requires --source and --output")

        cancel_event = threading.Event()
        try:
            signal.signal(signal.SIGINT, lambda *_: cancel_event.set())
        except (OSError, ValueError):
            pass
        hooks = {
            "message": lambda text: (sys.stdout.write(text), sys.stdout.flush()),
            "status": lambda text: print(text, flush=True),
            "progress": lambda _value: None,
            "pulse": lambda: None,
            "cancelled": cancel_event.is_set,
            "error": lambda _title, message: print(message, file=sys.stderr),
        }
        cfg = ConvertConfig(
            source=args.source,
            output=args.output,
            title=args.title,
            seek_seconds=args.seek,
            decode_ahead=args.decode_ahead,
            threads=args.threads,
            quality=args.quality,
            audio_mode=args.audio,
        )
        return 0 if Engine(args.n64_inst, hooks).convert(cfg) else 1

    app = ConverterApp(args.n64_inst)
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
