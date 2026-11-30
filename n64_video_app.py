#!/usr/bin/env python3
"""Turn any video into a bootable Nintendo 64 ROM (H.264 video + ULC audio).

The GUI automatically tries progressively smaller encode profiles until the
result fits a 64 MB ROM. Profile measurements run in parallel, and the full
encode can be given an explicit thread count. A headless --cli mode uses the
exact same engine, which is handy for testing and scripting.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

DEFAULT_N64_INST = os.environ.get("N64_INST", "/home/goereaver/.local/opt/libdragon")
MIB = 1024 * 1024
ROM_LIMIT_MB = 64  # the only supported target
ROM_LIMIT = ROM_LIMIT_MB * MIB
ROM_OVERHEAD = int(1.5 * MIB)  # ELF + DFS headers + padding, with headroom
SAMPLE_SECONDS = 20.0
AUTO_QUALITY = "Auto (fit ROM size)"
AUTO_AUDIO = "From profile"
AUDIO_MONO = "Mono (smallest)"
AUDIO_STEREO = "Stereo (best)"


@dataclass(frozen=True)
class Profile:
    name: str
    width: int
    fps: int
    quality: int
    channels: int
    ulc_kbps: int
    ffmpeg_opts: tuple[str, ...] = ()
    note: str = ""


# Ordered from best-looking to smallest. The app walks down this list until
# the measured encode fits the ROM budget.
PROFILES = (
    Profile("High", 320, 24, 85, 2, 96, note="Best picture, short clips only"),
    Profile("Quality", 320, 24, 75, 2, 64, note="Same as the Big Buck Bunny ROM"),
    Profile("Balanced", 320, 24, 70, 2, 48, note="Good picture, less audio"),
    Profile("Compact", 288, 20, 60, 1, 32, note="Mono audio, fewer frames"),
    Profile("Small", 256, 16, 45, 1, 24, note="Noticeably smaller"),
    Profile("Tiny", 192, 12, 30, 1, 20, note="Low resolution and frame rate"),
    Profile(
        "Emergency",
        160,
        8,
        0,
        1,
        16,
        ("-crf", "42", "-maxrate", "64k", "-bufsize", "32k"),
        "Last resort: very rough picture",
    ),
)


@dataclass
class ConvertConfig:
    source: str
    output: str
    title: str
    seek_seconds: float
    decode_ahead: int
    threads: int  # 0 = let FFmpeg/x264 choose
    quality: str
    audio_mode: str


@dataclass
class VideoInfo:
    path: str
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool


class Cancelled(Exception):
    """Raised when the user presses Cancel."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def fmt_duration(seconds: float) -> str:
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
    if not value:
        return 0.0
    try:
        num, den = value.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe_video(path: str | Path) -> VideoInfo:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe was not found in PATH (install ffmpeg)")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration,nb_frames",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if not videos:
        raise RuntimeError("The selected file has no video stream")
    video = videos[0]

    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        frames = float(video.get("nb_frames") or 0)
        rate = parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        if frames > 0 and rate > 0:
            duration = frames / rate
    if duration <= 0:
        raise RuntimeError("Could not determine the video duration")

    fps = parse_rate(video.get("avg_frame_rate")) or parse_rate(video.get("r_frame_rate")) or 24.0
    return VideoInfo(
        path=str(path),
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=fps,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
    )


def make_analysis_clip(source: str | Path, output: str | Path, has_audio: bool) -> None:
    """Re-encode a short, seekable sample so profile estimates are comparable."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg was not found in PATH (install ffmpeg)")
    cmd = [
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
    ]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    cmd += [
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
        cmd += ["-c:a", "aac", "-b:a", "64k", "-ac", "2"]
    cmd.append(str(output))
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def asset_size(directory: str | Path, stem: str) -> int:
    total = 0
    for ext in (".h264", ".wav64", ".seek"):
        path = Path(directory) / f"{stem}{ext}"
        if path.is_file():
            total += path.stat().st_size
    return total


def videoconv_command(
    input_path: str | Path,
    outdir: str | Path,
    profile: Profile,
    seek_seconds: float,
    has_audio: bool,
    n64_inst: str,
    *,
    quick: bool,
    show_progress: bool,
    threads: int = 0,
) -> list[str]:
    tool = Path(n64_inst) / "bin" / "videoconv64"
    if not tool.is_file():
        raise RuntimeError(f"videoconv64 not found at {tool} (check N64_INST)")
    cmd = [str(tool), "-o", str(outdir)]
    if not show_progress:
        cmd.append("--no-progress")
    if quick:
        cmd.append("--quick")
    cmd += [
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
        f"ulc,mode=abr,bitrate={profile.ulc_kbps}",
    ]
    extra_opts = list(profile.ffmpeg_opts)
    if threads > 0:
        extra_opts += ["-threads", str(threads)]
    if extra_opts:
        # videoconv64 tokenizes this single argument itself.
        cmd += ["--ffmpeg-opts", " ".join(extra_opts)]
    if not has_audio:
        cmd.append("--no-audio")
    cmd.append(str(input_path))
    return cmd


MAIN_C_TEMPLATE = r"""#include <libdragon.h>

#ifndef DECODE_AHEAD_PICS
#define DECODE_AHEAD_PICS 8
#endif

#define MOVIE_FILE   "rom:/movie.h264"
#define AUDIO_HZ     44100
#define AUDIO_CH     0        // stereo ULC uses this channel and AUDIO_CH+1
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

static int osd_hold_frames(player_t *st)
{
    return (int)(OSD_HOLD_SEC * (st->fps > 0.0f ? st->fps : 24.0f));
}

static void draw_hud(player_t *st, int frame_idx, float time_sec)
{
    if (st->osd_timeout <= 0) return;

    int w = display_get_width();
    int h = display_get_height();

    rdpq_set_mode_fill(RGBA32(0, 0, 0, 255));
    rdpq_fill_rectangle(8, h - 92, 316, h - 8);
    rdpq_text_printf(NULL, FONT_ID, 16, h - 84, "START pause   A/B step frame");
    rdpq_text_printf(NULL, FONT_ID, 16, h - 68, "D-pad L/R: 10s   U/D: 60s");
    rdpq_text_printf(NULL, FONT_ID, 16, h - 52, "L/R volume %3d%%   Z toggle OSD",
        (int)(st->volume * 100));
    rdpq_text_printf(NULL, FONT_ID, 16, h - 36, "C-Up stop   %02d:%02d   frame %d",
        (int)(time_sec / 60), (int)time_sec % 60, frame_idx);

    if (st->paused) {
        rdpq_fill_rectangle(w - 78, 8, w - 8, 32);
        rdpq_text_printf(NULL, FONT_ID, w - 70, 12, "PAUSED");
    }
}

static void set_volume(player_t *st)
{
    mixer_ch_set_vol(AUDIO_CH,     st->volume, st->volume);
    mixer_ch_set_vol(AUDIO_CH + 1, st->volume, st->volume);
}

static void osd_callback(void *ctx, int frame_idx, float time_sec, fmv_control_t *ctrl)
{
    player_t *st = ctx;

    if (st->fps <= 0.0f && ctrl->video)
        st->fps = video_get_info(ctrl->video).framerate;

    if (st->osd_timeout > 0)
        st->osd_timeout--;

    joypad_poll();
    joypad_buttons_t btn = joypad_get_buttons_pressed(JOYPAD_PORT_1);

    if (btn.raw) {
        if (btn.z)
            st->osd_timeout = (st->osd_timeout > 0) ? 0 : osd_hold_frames(st);
        else
            st->osd_timeout = osd_hold_frames(st);
    }

    if (btn.l || btn.r) {
        st->volume += btn.r ? VOLUME_STEP : -VOLUME_STEP;
        if (st->volume < 0.0f) st->volume = 0.0f;
        if (st->volume > 1.0f) st->volume = 1.0f;
        set_volume(st);
    }

    if (btn.start) {
        if (st->paused) {
            if (ctrl->audio) {
                mixer_ch_play(AUDIO_CH, &ctrl->audio->wave);
                wav64_seek(ctrl->audio, AUDIO_CH, st->paused_at);
                set_volume(st);
            }
            st->paused = false;
            ctrl->pause(ctrl, false);
        } else {
            st->paused_at = time_sec;
            if (ctrl->audio)
                mixer_ch_stop(AUDIO_CH);
            st->paused = true;
            ctrl->pause(ctrl, true);
        }
    }

    if (btn.c_up)
        ctrl->stop(ctrl);

    float seek_delta = 0.0f;
    if (btn.d_left)  seek_delta -= 10.0f;
    if (btn.d_right) seek_delta += 10.0f;
    if (btn.d_down)  seek_delta -= 60.0f;
    if (btn.d_up)    seek_delta += 60.0f;
    if (seek_delta != 0.0f) {
        float t = ctrl->seek_time(ctrl, time_sec + seek_delta, false);
        if (t >= 0.0f && st->paused)
            st->paused_at = t;
    }

    if (st->paused && (btn.a || btn.b)) {
        int target = frame_idx + (btn.a ? 1 : -1);
        int actual = ctrl->seek_frame(ctrl, target, true);
        if (actual >= 0 && st->fps > 0.0f)
            st->paused_at = (float)actual / st->fps;
    }

    draw_hud(st, frame_idx, time_sec);
}

int main(void)
{
    player_t player = {
        .osd_timeout = (int)(OSD_HOLD_SEC * 24.0f),
        .volume = 1.0f,
    };

    joypad_init();
    debug_init_emulog();
    debug_init_usblog();

    dfs_init(DFS_DEFAULT_LOCATION);
    rdpq_init();
    yuv_init();

    wav64_init_compression(2);  // ULC
    audio_init(AUDIO_HZ, 8);
    mixer_init(8);
    set_volume(&player);

    rdpq_font_t *font = rdpq_font_load_builtin(FONT_BUILTIN_DEBUG_MONO);
    rdpq_text_register_font(FONT_ID, font);

    video_register_codec(&h264_codec);

    FILE *f = fopen(MOVIE_FILE, "rb");
    assertf(f, "Cannot open %s\n", MOVIE_FILE);
    fclose(f);

    debugf("Playing %s: H.264 + ULC, sync=audio clock, decode-ahead=%d\n",
        MOVIE_FILE, DECODE_AHEAD_PICS);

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


MAKEFILE_TEMPLATE = """# Generated by N64 Video Converter. Do not edit by hand.
N64_INST ?= @N64_INST@
export N64_INST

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
# Conversion engine (shared by GUI and CLI)
# ---------------------------------------------------------------------------


class Engine:
    def __init__(self, n64_inst: str, hooks: dict):
        self.n64_inst = str(n64_inst)
        self.hooks = hooks
        self.env = os.environ.copy()
        self.env["N64_INST"] = self.n64_inst
        self.processes: set[subprocess.Popen] = set()
        self.process_lock = threading.Lock()
        self.output_lock = threading.Lock()

    def _log(self, text: str) -> None:
        with self.output_lock:
            self.hooks.get("log", lambda _t: None)(text)

    def _status(self, text: str) -> None:
        with self.output_lock:
            self.hooks.get("status", lambda _t: None)(text)

    def _progress(self, fraction: float) -> None:
        self.hooks.get("progress", lambda _f: None)(max(0.0, min(1.0, fraction)))

    def _pulse(self) -> None:
        hook = self.hooks.get("pulse")
        if hook:
            hook()

    def _cancelled(self) -> bool:
        hook = self.hooks.get("cancelled")
        return bool(hook() if hook else False)

    def cancel_all(self) -> None:
        """Kill every child process immediately (used by Cancel / window close)."""
        with self.process_lock:
            processes = list(self.processes)
        for proc in processes:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass

    def _error(self, title: str, message: str) -> None:
        hook = self.hooks.get("error")
        if hook:
            hook(title, message)
        else:
            self._log(f"{title}: {message}\n")

    def _handle_line(self, line: str, show_progress: bool, label: str) -> None:
        match = re.search(r"(\d+(?:\.\d+)?)%", line) if show_progress else None
        if match and ("[" in line or "ETA" in line):
            try:
                self._progress(float(match.group(1)) / 100.0)
            except ValueError:
                pass
            self._status(f"{label}: {line}")
        else:
            self._log(line + "\n")

    def run_cmd(
        self,
        cmd: list[str | Path],
        *,
        cwd: str | Path,
        label: str,
        show_progress: bool = False,
    ) -> None:
        if self._cancelled():
            raise Cancelled()
        self._log("$ " + " ".join(shlex.quote(str(c)) for c in cmd) + "\n")
        proc = subprocess.Popen(
            [str(c) for c in cmd],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=self.env,
            start_new_session=True,
        )
        with self.process_lock:
            self.processes.add(proc)
        buffer = ""
        try:
            while True:
                char = proc.stdout.read(1)  # type: ignore[union-attr]
                if not char:
                    break
                if char in "\r\n":
                    line = buffer.strip()
                    buffer = ""
                    if line:
                        self._handle_line(line, show_progress, label)
                else:
                    buffer += char
                if self._cancelled():
                    raise Cancelled()
            if buffer.strip():
                self._handle_line(buffer.strip(), show_progress, label)
            rc = proc.wait()
        except BaseException:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            proc.wait()
            raise
        finally:
            with self.process_lock:
                self.processes.discard(proc)
        if rc != 0:
            raise RuntimeError(f"{label} failed with exit code {rc}")

    def candidate_profiles(self, cfg: ConvertConfig) -> tuple[list[Profile], int]:
        profiles = [replace(p) for p in PROFILES]
        if cfg.audio_mode == AUDIO_MONO:
            profiles = [
                replace(p, channels=1, ulc_kbps=min(p.ulc_kbps, 32)) for p in profiles
            ]
        elif cfg.audio_mode == AUDIO_STEREO:
            profiles = [
                replace(p, channels=2, ulc_kbps=max(p.ulc_kbps, 48)) for p in profiles
            ]

        if cfg.quality == AUTO_QUALITY:
            start = 0
        else:
            start = next((i for i, p in enumerate(profiles) if p.name == cfg.quality), 0)
        return profiles, start

    def write_project(
        self,
        work: Path,
        filesystem: Path,
        cfg: ConvertConfig,
        has_audio: bool,
    ) -> None:
        (work / "main.c").write_text(
            MAIN_C_TEMPLATE.replace("@DECODE@", str(cfg.decode_ahead)),
            encoding="utf-8",
        )
        extensions = [".h264"]
        if has_audio:
            extensions.append(".wav64")
        extensions.append(".seek")
        dfs_files = " ".join(f"filesystem/movie{ext}" for ext in extensions)
        makefile = (
            MAKEFILE_TEMPLATE.replace("@N64_INST@", self.n64_inst)
            .replace("@TITLE@", safe_title(cfg.title))
            .replace("@DECODE@", str(cfg.decode_ahead))
            .replace("@DFS@", dfs_files)
        )
        (work / "Makefile").write_text(makefile, encoding="utf-8")

    def too_long(self, info: VideoInfo, budget: int, smallest_bps: float) -> None:
        max_seconds = budget / smallest_bps if smallest_bps > 0 else 0.0
        estimate = smallest_bps * info.duration
        message = (
            f"This video is too long for a {ROM_LIMIT_MB} MB N64 ROM.\n\n"
            f"Duration: {fmt_duration(info.duration)}\n"
            f"Best-case estimate: {estimate / MIB:.1f} MiB of game data\n"
            f"Available: {budget / MIB:.1f} MiB\n\n"
            f"Even at the smallest settings, a {ROM_LIMIT_MB} MB ROM holds about "
            f"{fmt_duration(max_seconds)}. Trim the video and try again."
        )
        self._log(message + "\n")
        self._error("Video is too long", message)
        self._status("Video too long for a 64 MB ROM")

    def convert(self, cfg: ConvertConfig) -> bool:
        work = Path(tempfile.mkdtemp(prefix="n64conv-", dir="/tmp/opencode"))
        try:
            Path(cfg.output).parent.mkdir(parents=True, exist_ok=True)
            profiles, start = self.candidate_profiles(cfg)
            limit = ROM_LIMIT
            budget = limit - ROM_OVERHEAD

            self._status("Reading video metadata...")
            info = probe_video(cfg.source)
            self._log(
                f"Source: {fmt_duration(info.duration)} | {info.width}x{info.height} | "
                f"{info.fps:.3f} fps | {'audio' if info.has_audio else 'no audio'}\n"
            )
            self._log(f"ROM budget: 64 MB (assets <= {budget / MIB:.1f} MiB)\n")

            self._status("Making a 20-second analysis clip...")
            sample = work / "sample.mp4"
            make_analysis_clip(cfg.source, sample, info.has_audio)
            sample_info = probe_video(sample)
            sample_duration = sample_info.duration
            self._log(f"Analysis clip: {sample_duration:.2f} s\n")

            candidates = list(range(start, len(profiles)))
            workers = min(len(candidates), max(1, min(4, os.cpu_count() or 4)))
            self._status(
                f"Estimating {len(candidates)} profiles "
                f"({workers} parallel workers, {cfg.threads or 'auto'} encode threads)..."
            )
            measured: dict[int, tuple[float, int]] = {}

            def measure(idx: int) -> tuple[int, float, int]:
                profile = profiles[idx]
                estimate_dir = work / f"estimate-{idx}"
                estimate_dir.mkdir(exist_ok=True)
                cmd = videoconv_command(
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
                self.run_cmd(cmd, cwd=work, label=f"estimate {profile.name}")
                sample_bytes = asset_size(estimate_dir, "sample")
                return idx, sample_bytes / sample_duration, sample_bytes

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(measure, idx): idx for idx in candidates}
                for future in as_completed(futures):
                    if self._cancelled():
                        self.cancel_all()
                        raise Cancelled()
                    idx = futures[future]
                    try:
                        measured_idx, bps, sample_bytes = future.result()
                    except Cancelled:
                        raise
                    except Exception as exc:  # keep trying smaller profiles
                        self._log(f"  {profiles[idx].name}: estimate skipped ({exc})\n")
                        continue
                    measured[measured_idx] = (bps, sample_bytes)
                    estimated_assets = bps * info.duration
                    self._log(
                        f"  {profiles[idx].name:<10} {sample_bytes / 1024:8.0f} KiB / "
                        f"{sample_duration:.1f}s -> {estimated_assets / MIB:6.2f} MiB assets\n"
                    )
                    self._pulse()

            chosen: int | None = next(
                (
                    idx
                    for idx in candidates
                    if idx in measured and measured[idx][0] * info.duration <= budget
                ),
                None,
            )
            if chosen is None:
                if not measured:
                    raise RuntimeError("No encoding profile could be measured")
                smallest_bps = min(bps for bps, _bytes in measured.values())
                self.too_long(info, budget, smallest_bps)
                return False

            profile = profiles[chosen]
            self._log(
                f"Selected profile: {profile.name} "
                f"(estimated {measured[chosen][0] * info.duration / MIB:.2f} MiB)\n"
            )

            # Full encode, with another fallback in case the sample underestimated.
            filesystem = work / "filesystem"
            movie_link = work / "movie.mp4"
            if not movie_link.exists():
                os.symlink(str(Path(cfg.source).resolve()), movie_link)

            idx = chosen
            while True:
                if self._cancelled():
                    raise Cancelled()
                profile = profiles[idx]
                self._progress(0.0)
                self._status(f"Encoding: {profile.name}...")
                shutil.rmtree(filesystem, ignore_errors=True)
                filesystem.mkdir(parents=True, exist_ok=True)
                try:
                    cmd = videoconv_command(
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
                    self.run_cmd(cmd, cwd=work, label=f"encode {profile.name}", show_progress=True)
                except Cancelled:
                    raise
                except Exception as exc:
                    self._log(f"Encode with {profile.name} failed: {exc}\n")
                    if idx == len(profiles) - 1:
                        raise
                    idx += 1
                    continue

                assets = asset_size(filesystem, "movie")
                self._log(f"Full encode ({profile.name}): {assets / MIB:.2f} MiB\n")
                if assets <= budget:
                    break
                if idx == len(profiles) - 1:
                    self.too_long(info, budget, assets / info.duration)
                    return False
                self._log(f"Too large; stepping down to {profiles[idx + 1].name}...\n")
                idx += 1

            self.write_project(work, filesystem, cfg, info.has_audio)
            self._status("Building ROM...")
            self._progress(0.92)
            jobs = min(8, os.cpu_count() or 2)
            self.run_cmd(["make", "-j", str(jobs), "movie.z64"], cwd=work, label="ROM build")

            rom = work / "movie.z64"
            rom_size = rom.stat().st_size
            if rom_size > limit:
                self.too_long(info, budget, rom_size / info.duration)
                return False

            partial = Path(str(cfg.output) + ".part")
            shutil.copy2(rom, partial)
            os.replace(partial, cfg.output)

            self._progress(1.0)
            self._status(f"Done - {Path(cfg.output).name}, {rom_size / MIB:.2f} MiB, {profile.name}")
            self._log(f"SUCCESS: {cfg.output} ({rom_size / MIB:.2f} MiB, profile={profile.name})\n")
            return True

        except Cancelled:
            self._status("Cancelled")
            self._log("Cancelled by user.\n")
            return False
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip()
            self._status("Conversion failed")
            self._log(detail + "\n" if detail else "")
            self._error("Conversion failed", detail or str(exc))
            return False
        except Exception as exc:
            self._status("Conversion failed")
            self._log(f"ERROR: {exc}\n")
            self._error("Conversion failed", str(exc))
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# GTK interface
# ---------------------------------------------------------------------------


class ConverterWindow(Gtk.ApplicationWindow):
    def __init__(self, application=None, n64_inst: str = DEFAULT_N64_INST, **kwargs):
        super().__init__(application=application, **kwargs)
        self.n64_inst = n64_inst
        self.destroyed = False
        self.source: str | None = None
        self.engine: Engine | None = None
        self.cancel_event = threading.Event()
        self.output_user_edited = False
        self.output_setting = False

        self.set_title("N64 Video ROM Converter")
        self.set_default_size(900, 780)
        self.connect("close-request", self.on_close_request)

        self.build_ui()
        target = Gtk.DropTarget.new(Gio.File.__gtype__, Gdk.DragAction.COPY)
        target.connect("drop", self.on_drop)
        self.add_controller(target)

    # -- UI construction ---------------------------------------------------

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

        # Source -----------------------------------------------------------
        source_frame = Gtk.Frame(label="1. Source video")
        source_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        source_box.set_margin_top(10)
        source_box.set_margin_bottom(10)
        source_box.set_margin_start(12)
        source_box.set_margin_end(12)
        source_frame.set_child(source_box)

        source_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.choose_button = Gtk.Button(label="Choose video...")
        self.choose_button.connect("clicked", self.on_choose_source)
        self.source_label = Gtk.Label(label="No video selected. You can also drag a file here.")
        self.source_label.set_halign(Gtk.Align.START)
        self.source_label.set_hexpand(True)
        self.source_label.set_wrap(True)
        source_row.append(self.choose_button)
        source_row.append(self.source_label)
        source_box.append(source_row)
        root.append(source_frame)

        # Settings ---------------------------------------------------------
        settings_frame = Gtk.Frame(label="2. ROM settings")
        settings_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        settings_box.set_margin_top(10)
        settings_box.set_margin_bottom(10)
        settings_box.set_margin_start(12)
        settings_box.set_margin_end(12)
        settings_frame.set_child(settings_box)

        grid = Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(8)
        settings_box.append(grid)

        self.output_entry = Gtk.Entry()
        self.output_entry.set_hexpand(True)
        self.output_entry.set_text(str(Path.home() / "movie.z64"))
        self.output_entry.connect("changed", self.on_output_changed)
        output_button = Gtk.Button(label="Browse...")
        output_button.connect("clicked", self.on_choose_output)
        output_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        output_row.append(self.output_entry)
        output_row.append(output_button)
        self.add_setting_row(grid, 0, "ROM output:", output_row)

        self.title_entry = Gtk.Entry()
        self.title_entry.set_hexpand(True)
        self.title_entry.set_text("N64 Movie")
        self.title_entry.set_max_length(20)
        self.add_setting_row(grid, 1, "ROM title:", self.title_entry)

        self.quality_combo = self.make_dropdown(
            [AUTO_QUALITY] + [profile.name for profile in PROFILES], 0
        )
        quality_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        quality_box.append(self.quality_combo)
        hint = Gtk.Label(label="Start here; smaller profiles are tried as needed")
        hint.add_css_class("dim-label")
        quality_box.append(hint)
        self.add_setting_row(grid, 2, "Starting quality:", quality_box)

        self.audio_combo = self.make_dropdown([AUTO_AUDIO, AUDIO_MONO, AUDIO_STEREO], 0)
        self.add_setting_row(grid, 3, "Audio:", self.audio_combo)

        seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.seek_spin = self.make_spin(1, 30, 1, 5)
        seek_row.append(self.seek_spin)
        seek_hint = Gtk.Label(label="seconds between seek points")
        seek_hint.add_css_class("dim-label")
        seek_row.append(seek_hint)
        self.add_setting_row(grid, 4, "Seek points:", seek_row)

        self.decode_spin = self.make_spin(4, 16, 1, 12)
        self.add_setting_row(grid, 5, "Decode-ahead frames:", self.decode_spin)

        threads_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.threads_spin = self.make_spin(0, 16, 1, 0)
        threads_row.append(self.threads_spin)
        threads_hint = Gtk.Label(label="0 = let FFmpeg/x264 choose")
        threads_hint.add_css_class("dim-label")
        threads_row.append(threads_hint)
        self.add_setting_row(grid, 6, "Encode threads:", threads_row)

        controls = Gtk.Label(
            label=(
                "Generated ROM controls: START pause/resume, A/B frame step, "
                "D-pad seek, L/R volume, Z OSD, C-Up stop"
            )
        )
        controls.set_halign(Gtk.Align.START)
        controls.set_wrap(True)
        controls.add_css_class("dim-label")
        settings_box.append(controls)
        root.append(settings_frame)

        # Progress ---------------------------------------------------------
        progress_frame = Gtk.Frame(label="3. Convert")
        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        progress_box.set_margin_top(10)
        progress_box.set_margin_bottom(10)
        progress_box.set_margin_start(12)
        progress_box.set_margin_end(12)
        progress_frame.set_child(progress_box)

        self.status_label = Gtk.Label(label="Ready")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_hexpand(True)
        self.status_label.set_wrap(True)
        progress_box.append(self.status_label)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_pulse_step(0.05)
        progress_box.append(self.progress)

        log_frame = Gtk.Frame(label="Log")
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_monospace(True)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD)
        self.log_view.set_size_request(-1, 180)
        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_child(self.log_view)
        log_frame.set_child(log_scroll)
        progress_box.append(log_frame)

        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        button_box.set_halign(Gtk.Align.END)
        self.cancel_button = Gtk.Button(label="Cancel")
        self.cancel_button.add_css_class("destructive-action")
        self.cancel_button.set_sensitive(False)
        self.cancel_button.connect("clicked", self.on_cancel)
        self.convert_button = Gtk.Button(label="Convert to ROM")
        self.convert_button.add_css_class("suggested-action")
        self.convert_button.set_sensitive(False)
        self.convert_button.connect("clicked", self.on_convert)
        button_box.append(self.cancel_button)
        button_box.append(self.convert_button)
        progress_box.append(button_box)
        root.append(progress_frame)

    @staticmethod
    def add_setting_row(grid: Gtk.Grid, row: int, label_text: str, widget: Gtk.Widget) -> None:
        label = Gtk.Label(label=label_text)
        label.set_halign(Gtk.Align.START)
        label.set_valign(Gtk.Align.CENTER)
        grid.attach(label, 0, row, 1, 1)
        widget.set_hexpand(True)
        grid.attach(widget, 1, row, 1, 1)

    @staticmethod
    def make_dropdown(items: list[str], selected: int = 0) -> Gtk.DropDown:
        dropdown = Gtk.DropDown.new(Gtk.StringList.new(items), None)
        dropdown.set_selected(selected)
        return dropdown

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
        for ext in ("mp4", "mkv", "webm", "avi", "mov", "m4v", "ts", "flv", "wmv"):
            video_filter.add_pattern(f"*.{ext}")
        video_filter.add_mime_type("video/*")
        any_filter = Gtk.FileFilter()
        any_filter.set_name("All files")
        any_filter.add_pattern("*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(video_filter)
        filters.append(any_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(video_filter)
        dialog.open(self, None, self.on_source_chosen)

    def on_source_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.open_finish(result)
            path = file.get_path()
            if path:
                self.set_source(path)
        except Exception:
            pass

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
            self.output_setting = True
            self.output_entry.set_text(str(source_path.with_suffix(".z64")))
            self.output_setting = False
        self.title_entry.set_text(safe_title(source_path.stem.replace("_", " ").replace("-", " ")))

    def on_output_changed(self, _entry: Gtk.Entry) -> None:
        if not self.output_setting:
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
        rom_filter.add_pattern("*.v64")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(rom_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(rom_filter)
        dialog.save(self, None, self.on_output_chosen)

    def on_output_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.save_finish(result)
            path = file.get_path()
            if path:
                self.output_setting = True
                self.output_entry.set_text(path)
                self.output_setting = False
                self.output_user_edited = True
        except Exception:
            pass

    # -- Conversion --------------------------------------------------------

    @staticmethod
    def combo_text(dropdown: Gtk.DropDown) -> str:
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
            quality=self.combo_text(self.quality_combo) or AUTO_QUALITY,
            audio_mode=self.combo_text(self.audio_combo) or AUTO_AUDIO,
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

        def response(dialog: Gtk.MessageDialog, answer: int) -> None:
            dialog.destroy()
            if answer == Gtk.ResponseType.YES:
                action()

        dialog.connect("response", response)
        dialog.present()

    def start_conversion(self, cfg: ConvertConfig) -> None:
        self.cancel_event = threading.Event()
        self.clear_log()
        self.append_log(f"Output: {cfg.output}\n")
        self.set_busy(True)
        self.engine = Engine(
            self.n64_inst,
            {
                "log": lambda text: self.ui(self.append_log, text),
                "status": lambda text: self.ui(self.set_status, text),
                "progress": lambda value: self.ui(self.progress.set_fraction, value),
                "pulse": lambda: self.ui(self.progress.pulse),
                "cancelled": self.cancel_event.is_set,
                "error": lambda title, message: self.ui(self.show_error, title, message),
            },
        )

        def worker() -> None:
            try:
                self.engine.convert(cfg)  # type: ignore[union-attr]
            finally:
                self.ui(self.set_busy, False)

        threading.Thread(target=worker, daemon=True).start()

    def on_cancel(self, _button: Gtk.Button) -> None:
        self.cancel_event.set()
        if self.engine:
            self.engine.cancel_all()
        self.cancel_button.set_sensitive(False)
        self.status_label.set_label("Cancelling...")

    # -- UI helpers --------------------------------------------------------

    def ui(self, function, *args, **kwargs) -> None:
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

    def clear_log(self) -> None:
        self.log_view.get_buffer().set_text("")

    def append_log(self, text: str) -> None:
        buffer = self.log_view.get_buffer()
        buffer.insert(buffer.get_end_iter(), text)
        lines = buffer.get_line_count()
        if lines > 1200:
            buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(lines - 1200))
        self.log_view.scroll_to_iter(buffer.get_end_iter(), 0.0, False, 0.0, 0.0)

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
        dialog.connect("response", lambda dialog, _response: dialog.destroy())
        dialog.present()

    def on_close_request(self, _window: Gtk.ApplicationWindow) -> bool:
        self.destroyed = True
        self.cancel_event.set()
        if self.engine:
            self.engine.cancel_all()
        return False


class ConverterApp(Gtk.Application):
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
    parser.add_argument("--quality", default=AUTO_QUALITY, help="Starting profile name or Auto")
    parser.add_argument("--audio", default=AUTO_AUDIO, help="From profile / Mono / Stereo")
    parser.add_argument("--seek", type=float, default=5.0, help="Seconds between seek points")
    parser.add_argument("--decode-ahead", type=int, default=12, help="Decoded frames to buffer")
    parser.add_argument("--threads", type=int, default=0, help="FFmpeg/x264 threads (0 = auto)")
    parser.add_argument("--n64-inst", default=DEFAULT_N64_INST, help="libdragon install path")
    args = parser.parse_args()

    if args.cli:
        if not args.source or not args.output:
            parser.error("--cli requires --source and --output")
        event = threading.Event()
        hooks = {
            "log": lambda text: sys.stdout.write(text),
            "status": lambda text: print(f"[status] {text}", flush=True),
            "progress": lambda _value: None,
            "pulse": lambda: None,
            "cancelled": event.is_set,
            "error": lambda title, message: print(f"[{title}] {message}", file=sys.stderr),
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
