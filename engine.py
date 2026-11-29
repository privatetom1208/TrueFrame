"""
TrueFrame engine
================
Everything that is not GUI: locating ffmpeg, probing files, deciding what
conversion a file needs, building the ffmpeg command line, re-timing
subtitles and running the job with progress reporting.

Conversions
-----------
PAL  -> film : 25 fps video is slowed down to 23.976 (or 24) fps.  Audio is
               slowed by the same factor (resampled = original pitch, or
               time-stretched = pitch kept).  Subtitles and chapters are
               re-timed so everything stays in sync.
NTSC -> film : 29.97 fps video has its 3:2 pulldown removed (inverse
               telecine) or its duplicate frames dropped, giving 23.976 fps.
               Running time does not change, so audio is copied untouched.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Optional

APP_NAME = "TrueFrame"
APP_VERSION = "1.0.0"

VIDEO_EXTS = (
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".mpg", ".mpeg", ".mpe", ".m2v",
    ".vob", ".evo", ".ts", ".m2ts", ".mts", ".wmv", ".asf", ".flv", ".f4v",
    ".webm", ".ogv", ".ogm", ".3gp", ".3g2", ".divx", ".xvid", ".mxf",
    ".rm", ".rmvb", ".dv", ".qt", ".y4m",
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

FILM_23976 = Fraction(24000, 1001)
FILM_24 = Fraction(24, 1)

TEXT_SUB_CODECS = {
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text", "microdvd",
    "subviewer", "subviewer1", "sami", "realtext", "jacosub", "stl", "mpl2",
    "vplayer", "pjs", "eia_608",
}
BITMAP_SUB_CODECS = {
    "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
}
MKV_COPY_SUBS = {"subrip", "srt", "ass", "ssa", "webvtt"} | BITMAP_SUB_CODECS
MP4_AUDIO_COPY = {"aac", "ac3", "eac3", "mp3", "mp2", "alac", "opus"}

EXTERNAL_SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")


class EngineError(Exception):
    """Raised for problems the user should be told about in plain words."""


# --------------------------------------------------------------------------
# Locating ffmpeg / ffprobe
# --------------------------------------------------------------------------
def resource_path(*parts: str) -> Path:
    """Path to a bundled resource (works from source and from PyInstaller)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base.joinpath(*parts)


def _exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


LEGACY_MANAGED_DIR = Path.home() / ".trueframe" / "ffmpeg"   # where v1.0 used to download ffmpeg


def _default_managed_dir() -> Path:
    """Where the built-in downloader keeps ffmpeg.

    Built .exe (PyInstaller folder build): the app's own internal folder  <app>/_internal/ffmpeg
    Running from source: an 'ffmpeg' folder next to the scripts.
    Falls back to the user folder if that location can't be written to (e.g. Program Files),
    or if the app is a one-file build whose internal folder is wiped on exit.
    """
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    cand = base / "ffmpeg"
    try:
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            if exe_dir not in cand.resolve().parents:      # one-file build: temp dir, not persistent
                return LEGACY_MANAGED_DIR
        cand.mkdir(parents=True, exist_ok=True)
        probe = cand / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        return cand
    except OSError:
        return LEGACY_MANAGED_DIR


MANAGED_DIR = _default_managed_dir()


def find_tool(name: str, custom_dir: str = "") -> Optional[str]:
    exe = name + (".exe" if os.name == "nt" else "")
    candidates = []
    if custom_dir:
        candidates.append(Path(custom_dir) / exe)
    candidates += [
        MANAGED_DIR / exe,
        LEGACY_MANAGED_DIR / exe,      # copy downloaded by an earlier TrueFrame version
        _exe_dir() / "bin" / exe,
        _exe_dir() / exe,
        resource_path("bin", exe),
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which(name)


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
    )


@dataclass
class Tools:
    ffmpeg: str
    ffprobe: str
    encoders: set = field(default_factory=set)
    filters: set = field(default_factory=set)
    use_fps_mode: bool = True
    version: str = ""
    hw_ok: set = field(default_factory=set)       # hardware encoders verified to work on this PC

    @classmethod
    def detect(cls, custom_dir: str = "") -> "Tools":
        ff = find_tool("ffmpeg", custom_dir)
        fp = find_tool("ffprobe", custom_dir)
        if not ff or not fp:
            missing = " and ".join(n for n, p in (("ffmpeg", ff), ("ffprobe", fp)) if not p)
            raise EngineError(f"Could not find {missing}.")
        t = cls(ffmpeg=ff, ffprobe=fp)
        try:
            t.version = (_run([ff, "-hide_banner", "-version"]).stdout.splitlines() or [""])[0]
            enc = _run([ff, "-hide_banner", "-encoders"]).stdout
            t.encoders = set(re.findall(r"^\s[VAS][\w.]{4,6}\s+(\S+)", enc, re.M))
            flt = _run([ff, "-hide_banner", "-filters"]).stdout
            # flag column is 2-3 chars wide depending on the ffmpeg version; real entries contain "->"
            t.filters = set(re.findall(r"^\s[TSC.]{1,4}\s+(\S+)\s+[AVN|]+->", flt, re.M))
            t.use_fps_mode = "-fps_mode" in _run([ff, "-hide_banner", "-h", "full"], 90).stdout
        except Exception as exc:  # pragma: no cover - defensive
            raise EngineError(f"ffmpeg was found but could not be run: {exc}")
        return t

    def check(self) -> list:
        """Return a list of plain-language problems that would break conversions (empty = all good)."""
        problems = []
        m = re.search(r"version n?(\d+)\.(\d+)", self.version)
        if m and int(m.group(1)) < 5:
            problems.append(f"ffmpeg {m.group(1)}.{m.group(2)} is too old (5.0 or newer is needed).")
        missing = [f for f in ("fieldmatch", "decimate", "mpdecimate", "yadif", "setpts") if f not in self.filters]
        if missing:
            problems.append("This ffmpeg build is missing filters: " + ", ".join(missing) + ".")
        if "libx264" not in self.encoders:
            problems.append("This ffmpeg build has no H.264 (libx264) encoder.")
        # real end-to-end test of the NTSC inverse-telecine chain + encoder
        try:
            r = _run([self.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi",
                      "-i", "testsrc2=size=320x240:rate=30000/1001:duration=2",
                      "-vf", "fieldmatch,yadif=deint=interlaced,decimate",
                      "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                      "-f", "null", "-"], timeout=60)
            if r.returncode != 0:
                last = (r.stderr.strip().splitlines() or ["unknown error"])[-1]
                problems.append(f"The NTSC inverse-telecine test failed: {last}")
        except Exception as exc:
            problems.append(f"Could not run the ffmpeg self-test: {exc}")
        return problems

    def probe_hw(self) -> set:
        """Try a tiny real encode with every hardware encoder this ffmpeg has; keep the ones that work."""
        ok = set()
        for name in HW_ENCODERS:
            if name not in self.encoders:
                continue
            try:
                r = _run([self.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=size=1280x720:rate=30:duration=0.5"]
                         + video_encoder_args(name, 23, "medium")
                         + ["-frames:v", "8", "-f", "null", "-"], timeout=40)
                if r.returncode == 0:
                    ok.add(name)
            except Exception:
                pass
        self.hw_ok = ok
        return ok

    def has_filter(self, name: str) -> bool:
        return name in self.filters

    def has_encoder(self, name: str) -> bool:
        return name in self.encoders


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------
def parse_rate(text: Optional[str]) -> Optional[Fraction]:
    if not text:
        return None
    try:
        if "/" in text:
            n, d = text.split("/")
            if int(d) == 0 or int(n) == 0:
                return None
            return Fraction(int(n), int(d))
        v = Fraction(text)
        return v if v > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def classify_rate(fps: Optional[Fraction]) -> str:
    if not fps:
        return "OTHER"
    f = float(fps)
    if 24.8 <= f <= 25.2:
        return "PAL"
    if 29.7 <= f <= 30.3:
        return "NTSC"
    if 23.8 <= f <= 24.2:
        return "FILM"
    return "OTHER"


def fmt_rate(fps: Optional[Fraction]) -> str:
    if not fps:
        return "?"
    return f"{float(fps):.3f}".rstrip("0").rstrip(".")


def fmt_time(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass
class VStream:
    index: int
    codec: str
    width: int
    height: int
    fps: Optional[Fraction]
    field_order: str
    pix_fmt: str


@dataclass
class AStream:
    index: int
    pos: int
    codec: str
    channels: int
    rate: int
    lang: str
    title: str
    default: bool

    @property
    def label(self) -> str:
        ch = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(self.channels, f"{self.channels}ch")
        bits = [self.codec.upper(), ch]
        if self.rate:
            bits.append(f"{self.rate / 1000:g} kHz")
        if self.lang and self.lang != "und":
            bits.insert(0, self.lang)
        if self.title:
            bits.append(f"“{self.title}”")
        return " · ".join(bits)


@dataclass
class SStream:
    index: int
    pos: int
    codec: str
    lang: str
    title: str
    default: bool
    forced: bool

    @property
    def is_text(self) -> bool:
        return self.codec in TEXT_SUB_CODECS

    @property
    def is_bitmap(self) -> bool:
        return self.codec in BITMAP_SUB_CODECS

    @property
    def label(self) -> str:
        bits = []
        if self.lang and self.lang != "und":
            bits.append(self.lang)
        bits.append(self.codec.replace("hdmv_pgs_subtitle", "PGS").replace("dvd_subtitle", "VobSub").upper()
                    if self.is_bitmap else self.codec.upper())
        if self.title:
            bits.append(f"“{self.title}”")
        if self.forced:
            bits.append("forced")
        if self.default:
            bits.append("default")
        return " · ".join(bits)


@dataclass
class Chapter:
    start: float
    end: float
    title: str


@dataclass
class MediaInfo:
    path: str
    duration: float
    container: str
    size: int
    video: VStream
    audio: list
    subs: list
    chapters: list
    has_attachments: bool

    @property
    def kind(self) -> str:
        return classify_rate(self.video.fps)

    @property
    def is_matroska(self) -> bool:
        return "matroska" in self.container


def probe(path: str, tools: Tools) -> MediaInfo:
    path = os.path.abspath(path)
    r = _run([tools.ffprobe, "-v", "error", "-print_format", "json", "-show_format",
              "-show_streams", "-show_chapters", path], timeout=120)
    if r.returncode != 0:
        raise EngineError(f"Could not read this file: {r.stderr.strip() or 'unknown error'}")
    data = json.loads(r.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video = None
    audio, subs = [], []
    attachments = False
    for s in streams:
        ctype = s.get("codec_type")
        disp = s.get("disposition", {})
        tags = {k.lower(): v for k, v in s.get("tags", {}).items()}
        if ctype == "video" and not disp.get("attached_pic") and video is None:
            r_rate = parse_rate(s.get("r_frame_rate"))
            a_rate = parse_rate(s.get("avg_frame_rate"))
            fps = r_rate
            # prefer whichever rate looks like a known standard
            for cand in (r_rate, a_rate):
                if classify_rate(cand) != "OTHER":
                    fps = cand
                    break
            if fps is None:
                fps = a_rate
            video = VStream(
                index=s["index"], codec=s.get("codec_name", "?"),
                width=int(s.get("width", 0)), height=int(s.get("height", 0)),
                fps=fps, field_order=s.get("field_order", "unknown"),
                pix_fmt=s.get("pix_fmt", ""),
            )
        elif ctype == "audio":
            audio.append(AStream(
                index=s["index"], pos=len(audio), codec=s.get("codec_name", "?"),
                channels=int(s.get("channels", 2) or 2),
                rate=int(s.get("sample_rate", 0) or 0),
                lang=tags.get("language", "und"), title=tags.get("title", ""),
                default=bool(disp.get("default")),
            ))
        elif ctype == "subtitle":
            subs.append(SStream(
                index=s["index"], pos=len(subs), codec=s.get("codec_name", "?"),
                lang=tags.get("language", "und"), title=tags.get("title", ""),
                default=bool(disp.get("default")), forced=bool(disp.get("forced")),
            ))
        elif ctype == "attachment":
            attachments = True
    if video is None:
        raise EngineError("This file has no video stream.")

    duration = 0.0
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        pass

    chapters = []
    for c in data.get("chapters", []):
        try:
            chapters.append(Chapter(float(c["start_time"]), float(c["end_time"]),
                                    c.get("tags", {}).get("title", "")))
        except (KeyError, ValueError):
            continue

    return MediaInfo(
        path=path, duration=duration, container=fmt.get("format_name", ""),
        size=int(fmt.get("size", 0) or 0), video=video, audio=audio, subs=subs,
        chapters=chapters, has_attachments=attachments,
    )


# --------------------------------------------------------------------------
# Settings / job description
# --------------------------------------------------------------------------
@dataclass
class Settings:
    mode: str = "auto"              # auto | pal | ntsc
    film_rate: str = "23.976"       # PAL target: "23.976" | "24"
    ntsc_method: str = "ivtc"       # ivtc | decimate | mpdecimate
    field_order: str = "auto"       # auto | tff | bff   (IVTC)
    audio_pitch: str = "resample"   # resample (original pitch) | keep (time-stretch)
    deinterlace: bool = False       # PAL only, optional yadif
    vcodec: str = "libx264"         # libx264 | libx265 | ffv1
    crf: int = 18
    preset: str = "medium"
    container: str = "mkv"          # mkv | mp4 | mov
    acodec: str = "auto"            # auto | aac | ac3 | flac | libopus
    sub_mode: str = "keep"          # keep | burn | none
    retime_external_subs: bool = True
    out_dir: str = ""               # "" = next to the source file
    suffix: str = "_TrueFrame"
    overwrite: bool = False

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ExtSub:
    path: str
    lang: str = "und"
    title: str = ""


@dataclass
class Job:
    info: MediaInfo
    settings: Settings
    audio_sel: list            # stream indexes to keep
    sub_sel: list              # stream indexes to keep (sub_mode == keep)
    burn_idx: Optional[int] = None
    ext_subs: list = field(default_factory=list)
    out_path: str = ""


@dataclass
class Operation:
    kind: str                  # pal | ntsc | none
    in_fps: Fraction
    out_fps: Optional[Fraction]
    factor: Fraction           # time-stretch factor (>1 slows down); 1 for NTSC
    title: str
    detail: str
    warnings: list = field(default_factory=list)


def resolve_operation(info: MediaInfo, st: Settings) -> Operation:
    fps = info.video.fps
    if not fps:
        raise EngineError("Could not determine the frame rate of this video.")
    kind = info.kind
    mode = st.mode
    if mode == "auto":
        if kind == "PAL":
            mode = "pal"
        elif kind == "NTSC":
            mode = "ntsc"
        elif kind == "FILM":
            return Operation("none", fps, fps, Fraction(1),
                             "Already film rate",
                             f"{fmt_rate(fps)} fps is already a film frame rate – nothing to do.")
        else:
            raise EngineError(
                f"{fmt_rate(fps)} fps is not a PAL or NTSC rate. "
                "Pick PAL or NTSC manually in the Conversion tab if you know what it is.")
    warnings = []
    if mode == "pal":
        out = FILM_24 if st.film_rate == "24" else FILM_23976
        factor = fps / out
        if kind != "PAL":
            warnings.append(f"Source is {fmt_rate(fps)} fps, not 25 – check that PAL is really what you want.")
        pitch = "audio resampled (original pitch)" if st.audio_pitch == "resample" else "audio time-stretched (pitch kept)"
        return Operation(
            "pal", fps, out, factor, "PAL → Film (slow down)",
            f"{fmt_rate(fps)} → {fmt_rate(out)} fps, speed ×{float(1 / factor):.4f}, {pitch}.", warnings)
    # NTSC
    out = Fraction(24) if abs(float(fps) - 30) < 0.01 else FILM_23976
    if kind != "NTSC":
        warnings.append(f"Source is {fmt_rate(fps)} fps, not 29.97 – check that NTSC is really what you want.")
    method = {"ivtc": "inverse telecine", "decimate": "drop 1 duplicate in 5",
              "mpdecimate": "drop every duplicate (variable frame rate)"}[st.ntsc_method]
    if st.ntsc_method == "mpdecimate":
        return Operation("ntsc", fps, None, Fraction(1), "NTSC → Film (remove duplicates)",
                         f"{fmt_rate(fps)} fps, {method}. Audio untouched.", warnings)
    return Operation("ntsc", fps, out, Fraction(1), "NTSC → Film (remove duplicates)",
                     f"{fmt_rate(fps)} → {fmt_rate(out)} fps, {method}. Audio untouched.", warnings)


# --------------------------------------------------------------------------
# Subtitle re-timing
# --------------------------------------------------------------------------
_SRT_TS = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")
_ASS_TS = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")


def _scale_srt_ts(m: re.Match, f: float) -> str:
    h, mi, s, ms = int(m[1]), int(m[2]), int(m[3]), int(m[4].ljust(3, "0"))
    total = round((((h * 60 + mi) * 60 + s) * 1000 + ms) * f)
    h, rem = divmod(total, 3_600_000)
    mi, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{mi:02d}:{s:02d},{ms:03d}"


def retime_srt(text: str, factor: float) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        if "-->" in line:
            line = _SRT_TS.sub(lambda m: _scale_srt_ts(m, factor), line)
        out.append(line)
    return "".join(out)


def _scale_ass_ts(value: str, f: float) -> str:
    m = _ASS_TS.match(value.strip())
    if not m:
        return value
    h, mi, s, cs = (int(x) for x in m.groups())
    total = round((((h * 60 + mi) * 60 + s) * 100 + cs) * f)
    h, rem = divmod(total, 360_000)
    mi, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{mi:02d}:{s:02d}.{cs:02d}"


def retime_ass(text: str, factor: float) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        if line.startswith(("Dialogue:", "Comment:")):
            head, _, rest = line.partition(":")
            parts = rest.split(",", 9)
            if len(parts) >= 10:
                parts[1] = _scale_ass_ts(parts[1], factor)
                parts[2] = _scale_ass_ts(parts[2], factor)
                line = head + ":" + ",".join(parts)
        out.append(line)
    return "".join(out)


def retime_file(path: str, factor: float) -> None:
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig", errors="replace")
    text = retime_ass(text, factor) if p.suffix.lower() in (".ass", ".ssa") else retime_srt(text, factor)
    p.write_text(text, encoding="utf-8")


def _detect_charenc(path: str) -> Optional[str]:
    """Return an ffmpeg -sub_charenc value for non-UTF-8 external subtitles."""
    raw = Path(path).read_bytes()
    try:
        raw.decode("utf-8")
        return None
    except UnicodeDecodeError:
        pass
    for enc in ("utf-16",):
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return enc
    return "CP1252"


# --------------------------------------------------------------------------
# Command building
# --------------------------------------------------------------------------
@dataclass
class PrepStep:
    description: str
    cmd: list
    retime_path: Optional[str] = None
    retime_factor: float = 1.0


@dataclass
class Plan:
    operation: Operation
    prep: list
    cmd: list
    cwd: Optional[str]
    out_duration: float
    notes: list
    summary: dict = field(default_factory=dict)


def _f10(x) -> str:
    return f"{float(x):.10f}"


def _rate_str(fr: Fraction) -> str:
    return f"{fr.numerator}/{fr.denominator}"


def _ffmeta_escape(s: str) -> str:
    for ch in ("\\", "=", ";", "#", "\n"):
        s = s.replace(ch, "\\" + ch)
    return s


def default_audio_kbps(codec: str, channels: int) -> int:
    kbps = min(640, 96 * max(1, channels))
    if codec == "libopus":
        kbps = min(510, 64 * max(1, channels))
    return kbps


VIDEO_LABELS = {
    "libx264": "H.264 (x264)",
    "libx265": "H.265 / HEVC (x265)",
    "ffv1": "FFV1 (lossless)",
}
HW_ENCODERS = {
    "h264_nvenc": "H.264 – NVIDIA (NVENC)",
    "hevc_nvenc": "H.265 – NVIDIA (NVENC)",
    "h264_qsv": "H.264 – Intel (Quick Sync)",
    "hevc_qsv": "H.265 – Intel (Quick Sync)",
    "h264_amf": "H.264 – AMD (AMF)",
    "hevc_amf": "H.265 – AMD (AMF)",
    "h264_videotoolbox": "H.264 – Apple (VideoToolbox)",
    "hevc_videotoolbox": "H.265 – Apple (VideoToolbox)",
}
VIDEO_LABELS.update(HW_ENCODERS)

_NVENC_PRESET = {"ultrafast": "p1", "superfast": "p2", "veryfast": "p3", "faster": "p3", "fast": "p4",
                 "medium": "p5", "slow": "p6", "slower": "p7", "veryslow": "p7"}
_QSV_PRESET = {"ultrafast": "veryfast", "superfast": "veryfast"}


def video_encoder_args(vcodec: str, crf: int, preset: str, ten_bit: bool = False,
                       mp4like: bool = False) -> list:
    """ffmpeg arguments for one video encoder (software or hardware) at a CRF-like quality."""
    a = ["-c:v", vcodec]
    if vcodec in ("libx264", "libx265"):
        a += ["-crf", str(crf), "-preset", preset,
              "-pix_fmt", "yuv420p10le" if (vcodec == "libx265" and ten_bit) else "yuv420p"]
        if vcodec == "libx265":
            a += ["-x265-params", "log-level=error"]
    elif vcodec == "ffv1":
        a += ["-level", "3", "-coder", "1", "-context", "1", "-g", "1", "-slicecrc", "1"]
    elif vcodec.endswith("_nvenc"):
        a += ["-preset", _NVENC_PRESET.get(preset, "p5"), "-rc", "vbr", "-cq", str(crf),
              "-b:v", "0", "-pix_fmt", "yuv420p"]
    elif vcodec.endswith("_qsv"):
        a += ["-preset", _QSV_PRESET.get(preset, preset), "-global_quality", str(crf), "-pix_fmt", "nv12"]
    elif vcodec.endswith("_amf"):
        a += ["-quality", "quality", "-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf + 2),
              "-pix_fmt", "yuv420p"]
        if vcodec.startswith("h264"):
            a += ["-qp_b", str(crf + 4)]
    elif vcodec.endswith("_videotoolbox"):
        a += ["-q:v", str(max(1, min(100, 100 - crf * 2))), "-pix_fmt", "yuv420p"]
    if mp4like and (vcodec == "libx265" or vcodec.startswith("hevc_")):
        a += ["-tag:v", "hvc1"]
    return a


def encoder_text(st: "Settings") -> str:
    name = VIDEO_LABELS.get(st.vcodec, st.vcodec)
    if st.vcodec == "ffv1":
        return name
    extra = f", preset {st.preset}" if st.vcodec in ("libx264", "libx265") else ""
    return f"{name}, quality {st.crf}{extra}"


def build_plan(job: Job, tools: Tools, tmp: str) -> Plan:
    info, st = job.info, job.settings
    job.out_path = os.path.abspath(job.out_path)
    v = info.video
    op = resolve_operation(info, st)
    if op.kind == "none":
        raise EngineError(op.detail)

    notes: list[str] = list(op.warnings)
    container = st.container
    mp4like = container in ("mp4", "mov")
    factor = float(op.factor)

    vcodec = st.vcodec
    if not tools.has_encoder(vcodec):
        raise EngineError(f"This ffmpeg build has no {vcodec} encoder.")
    if vcodec == "ffv1" and container != "mkv":
        notes.append("FFV1 only fits in MKV – switched the container to MKV.")
        container, mp4like = "mkv", False

    prep: list[PrepStep] = []
    inputs: list[list[str]] = [["-i", info.path]]   # index 0 = the source

    def add_input(*args: str) -> int:
        inputs.append(list(args))
        return len(inputs) - 1

    # ------------------------------------------------------------------ video
    nodes: list[tuple[str, object]] = []   # ('f', filter) or ('ov', stream_index_in_input1_or_0)
    burn_cwd = None

    if op.kind == "pal":
        if st.deinterlace:
            nodes.append(("f", "yadif=deint=interlaced"))
    else:
        if st.ntsc_method == "ivtc":
            if not tools.has_filter("fieldmatch") or not tools.has_filter("decimate"):
                raise EngineError("This ffmpeg build lacks the fieldmatch/decimate filters.")
            order = st.field_order
            if order == "auto":
                order = {"tt": "tff", "bb": "bff"}.get(v.field_order, "auto")
            fm = "fieldmatch" + ("" if order == "auto" else f"=order={order}")
            nodes.append(("f", fm))
            nodes.append(("f", "yadif=deint=interlaced"))
            nodes.append(("f", "decimate"))
        elif st.ntsc_method == "decimate":
            nodes.append(("f", "decimate"))
        else:
            nodes.append(("f", "mpdecimate"))

    # ------------------------------------------------------- subtitle planning
    # Each entry describes one OUTPUT subtitle stream.
    sub_out: list[dict] = []
    bitmap_input: Optional[int] = None

    def need_bitmap_input() -> int:
        nonlocal bitmap_input
        if bitmap_input is None:
            if op.kind == "pal":
                bitmap_input = add_input("-itsscale", _f10(factor), "-i", info.path)
            else:
                bitmap_input = 0
        return bitmap_input

    if st.sub_mode == "burn" and job.burn_idx is not None:
        s = next((x for x in info.subs if x.index == job.burn_idx), None)
        if s is None:
            raise EngineError("The subtitle track chosen for burn-in no longer exists.")
        if s.is_text:
            if not tools.has_filter("subtitles"):
                raise EngineError("This ffmpeg build cannot burn in subtitles (no libass).")
            burn_file = os.path.join(tmp, "burn.ass")
            prep.append(PrepStep(
                f"Extracting subtitle track {s.pos + 1} for burn-in",
                [tools.ffmpeg, "-nostdin", "-y", "-v", "error", "-i", info.path,
                 "-map", f"0:{s.index}", "-c:s", "ass", burn_file]))
            nodes.append(("f", "subtitles=burn.ass"))
            burn_cwd = tmp
        elif s.is_bitmap:
            nodes.append(("ov", s.index))
        else:
            notes.append(f"Subtitle track {s.pos + 1} ({s.codec}) can't be burned in – skipped.")
    elif st.sub_mode == "keep":
        for idx in job.sub_sel:
            s = next((x for x in info.subs if x.index == idx), None)
            if s is None:
                continue
            if mp4like and s.is_bitmap:
                notes.append(f"Subtitle track {s.pos + 1} ({s.codec}) is image-based and can't go into "
                             f"{container.upper()} – dropped. Use MKV to keep it.")
                continue
            if not (s.is_text or s.is_bitmap):
                notes.append(f"Subtitle track {s.pos + 1} ({s.codec}) is not supported – dropped.")
                continue
            if op.kind == "pal" and s.is_text:
                ext = "ass" if s.codec in ("ass", "ssa") else "srt"
                path = os.path.join(tmp, f"sub_{s.index}.{ext}")
                prep.append(PrepStep(
                    f"Re-timing subtitle track {s.pos + 1}",
                    [tools.ffmpeg, "-nostdin", "-y", "-v", "error", "-i", info.path,
                     "-map", f"0:{s.index}", "-c:s", ext if ext == "ass" else "srt", path],
                    retime_path=path, retime_factor=factor))
                sub_out.append(dict(kind="file", path=path, lang=s.lang, title=s.title,
                                    default=s.default, forced=s.forced, codec=ext))
            elif op.kind == "pal" and s.is_bitmap:
                sub_out.append(dict(kind="stream", input=need_bitmap_input(), index=s.index,
                                    codec=s.codec, lang=s.lang, title=s.title))
            else:
                sub_out.append(dict(kind="stream", input=0, index=s.index, codec=s.codec,
                                    lang=s.lang, title=s.title))
        for n, ext_sub in enumerate(job.ext_subs):
            suffix = Path(ext_sub.path).suffix.lower()
            ext = "ass" if suffix in (".ass", ".ssa") else "srt"
            path = os.path.join(tmp, f"ext_{n}.{ext}")
            cmd = [tools.ffmpeg, "-nostdin", "-y", "-v", "error"]
            enc = _detect_charenc(ext_sub.path)
            if enc:
                cmd += ["-sub_charenc", enc]
            cmd += ["-i", ext_sub.path, "-map", "0:0", "-c:s", ext if ext == "ass" else "srt", path]
            do_retime = op.kind == "pal" and st.retime_external_subs
            prep.append(PrepStep(
                f"Preparing external subtitle “{Path(ext_sub.path).name}”", cmd,
                retime_path=path if do_retime else None, retime_factor=factor))
            sub_out.append(dict(kind="file", path=path, lang=ext_sub.lang, title=ext_sub.title,
                                default=False, forced=False, codec=ext))

    # video filter graph -------------------------------------------------
    if op.kind == "pal":
        nodes.append(("f", f"setpts=PTS*{_f10(factor)}"))

    has_overlay = any(k == "ov" for k, _ in nodes)
    vmap_args: list[str] = []
    if has_overlay:
        parts, label = [], f"0:{v.index}"
        for i, (k, val) in enumerate(nodes):
            out = "vout" if i == len(nodes) - 1 else f"n{i}"
            if k == "f":
                parts.append(f"[{label}]{val}[{out}]")
            else:
                parts.append(f"[{label}][0:{val}]overlay[{out}]")
            label = out
        vmap_args = ["-filter_complex", ";".join(parts), "-map", "[vout]"]
    else:
        vf = ",".join(str(val) for _, val in nodes)
        vmap_args = ["-map", f"0:{v.index}", "-vf", vf]

    # video encoder ------------------------------------------------------
    venc = video_encoder_args(vcodec, st.crf, st.preset, ten_bit="10" in v.pix_fmt, mp4like=mp4like)

    sync = "-fps_mode" if tools.use_fps_mode else "-vsync"
    if op.out_fps is not None:
        rate_args = ["-r", _rate_str(op.out_fps), sync, "cfr"]
    else:
        rate_args = [sync, "vfr"]

    # ------------------------------------------------------------------ audio
    aargs: list[str] = []
    audio_actions: list[str] = []
    for k, idx in enumerate(job.audio_sel):
        a = next((x for x in info.audio if x.index == idx), None)
        if a is None:
            continue
        aargs += ["-map", f"0:{a.index}"]
        codec = st.acodec
        needs_encode = op.kind == "pal"
        if codec == "auto":
            codec = "aac" if needs_encode else "copy"
        if codec != "copy":
            needs_encode = True
        if codec == "ac3" and a.channels > 6:
            notes.append(f"Audio track {a.pos + 1} has {a.channels} channels – AC-3 can't do that, using AAC.")
            codec = "aac"
        if mp4like and codec in ("flac", "libopus"):
            notes.append(f"{codec.upper()} audio isn't reliably playable in {container.upper()} – using AAC.")
            codec = "aac"
        if codec == "copy" and mp4like and a.codec not in MP4_AUDIO_COPY:
            notes.append(f"Audio track {a.pos + 1} ({a.codec}) can't be copied into {container.upper()} – re-encoding to AAC.")
            codec = "aac"
            needs_encode = True
        if codec != "copy" and not tools.has_encoder(codec):
            notes.append(f"No {codec} encoder in this ffmpeg – using AAC.")
            codec = "aac"
        if op.kind == "pal":
            sr = a.rate or 48000
            if st.audio_pitch == "keep":
                aargs += [f"-filter:a:{k}", f"atempo={_f10(1 / factor)}"]
            else:
                aargs += [f"-filter:a:{k}", f"asetrate={round(sr / factor)},aresample={sr}"]
        aargs += [f"-c:a:{k}", codec]
        audio_actions.append(codec)
        if codec in ("aac", "ac3", "libopus"):
            aargs += [f"-b:a:{k}", f"{default_audio_kbps(codec, a.channels)}k"]

    # -------------------------------------------------------------- subtitles
    sargs: list[str] = []
    for k, so in enumerate(sub_out):
        if so["kind"] == "file":
            i = add_input("-i", so["path"])
            sargs += ["-map", f"{i}:0"]
            sargs += [f"-c:s:{k}", "mov_text" if mp4like else "copy"]
            if so.get("lang"):
                sargs += [f"-metadata:s:s:{k}", f"language={so['lang']}"]
            if so.get("title"):
                sargs += [f"-metadata:s:s:{k}", f"title={so['title']}"]
            flags = [f for f, on in (("default", so.get("default")), ("forced", so.get("forced"))) if on]
            sargs += [f"-disposition:s:{k}", "+".join(flags) if flags else "0"]
        else:
            sargs += ["-map", f"{so['input']}:{so['index']}"]
            if mp4like:
                sargs += [f"-c:s:{k}", "mov_text"]
            elif so["codec"] in MKV_COPY_SUBS:
                sargs += [f"-c:s:{k}", "copy"]
            else:
                sargs += [f"-c:s:{k}", "srt"]

    # ------------------------------------------------------ chapters/metadata
    meta_args: list[str] = ["-map_metadata", "0"]
    if info.chapters and op.kind == "pal":
        meta_path = os.path.join(tmp, "chapters.ffmeta")
        lines = [";FFMETADATA1"]
        for c in info.chapters:
            lines += ["[CHAPTER]", "TIMEBASE=1/1000",
                      f"START={round(c.start * 1000 * factor)}",
                      f"END={round(c.end * 1000 * factor)}"]
            if c.title:
                lines.append(f"title={_ffmeta_escape(c.title)}")
        Path(meta_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        mi = add_input("-f", "ffmetadata", "-i", meta_path)
        meta_args += ["-map_chapters", str(mi)]
    else:
        meta_args += ["-map_chapters", "0"]

    attach_args: list[str] = []
    if (container == "mkv" and info.is_matroska and info.has_attachments
            and st.sub_mode == "keep" and sub_out):
        attach_args = ["-map", "0:t?", "-c:t", "copy"]

    # ------------------------------------------------------------- assemble
    cmd = [tools.ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "warning",
           "-progress", "pipe:1", "-nostats"]
    for inp in inputs:
        cmd += inp
    cmd += vmap_args + venc + rate_args + aargs
    cmd += sargs if sub_out else []
    if not sub_out:
        cmd += ["-sn"]
    cmd += meta_args + attach_args
    if mp4like:
        cmd += ["-movflags", "+faststart"]
    cmd += ["-dn", job.out_path]

    # output name must carry the right extension
    if not job.out_path.lower().endswith("." + container):
        job.out_path = str(Path(job.out_path).with_suffix("." + container))
        cmd[-1] = job.out_path

    out_duration = info.duration * (factor if op.kind == "pal" else 1.0)
    # human-readable summary for the end-of-run report
    if not audio_actions:
        audio_summary = "none"
    else:
        codecs = sorted(set(audio_actions))
        if op.kind == "pal":
            how = ("time-stretched (pitch kept)" if st.audio_pitch == "keep"
                   else "slowed with resampling (original pitch)")
            audio_summary = f"{len(audio_actions)} track(s) {how}, encoded as " + ", ".join(c.upper() for c in codecs)
        elif codecs == ["copy"]:
            audio_summary = f"{len(audio_actions)} track(s) copied untouched"
        else:
            audio_summary = f"{len(audio_actions)} track(s) re-encoded as " + ", ".join(c.upper() for c in codecs)
    burned = any(k == "ov" or str(val).startswith("subtitles=") for k, val in nodes)
    if st.sub_mode == "burn":
        sub_summary = "1 track burned into the video" if burned else "none"
    elif st.sub_mode == "none" or not sub_out:
        sub_summary = "removed" if st.sub_mode == "none" else "none"
    else:
        sub_summary = f"{len(sub_out)} track(s) kept" + (" and re-timed to match" if op.kind == "pal" else "")
    summary = {"audio": audio_summary, "subs": sub_summary, "encoder": encoder_text(st)}
    return Plan(op, prep, cmd, burn_cwd, out_duration, notes, summary)


def describe_command(cmd: list) -> str:
    return subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)


# --------------------------------------------------------------------------
# ffmpeg downloader
# --------------------------------------------------------------------------
_UA = {"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
_BTBN_API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/tags/latest"
_BTBN_DL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"


def _download_candidates() -> list:
    system = platform.system()
    if system == "Windows":
        plat, ext = "win64", "zip"
    elif system == "Linux":
        arm = platform.machine().lower() in ("aarch64", "arm64")
        plat, ext = ("linuxarm64" if arm else "linux64"), "tar.xz"
    else:
        raise EngineError("Automatic download isn't available on this system. "
                          "Install ffmpeg yourself (macOS: 'brew install ffmpeg').")
    master = f"ffmpeg-master-latest-{plat}-gpl.{ext}"
    names = []
    try:   # newest stable release branch (e.g. n8.0) that really exists right now
        req = urllib.request.Request(_BTBN_API, headers=_UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            assets = {a["name"]: a["browser_download_url"] for a in json.load(r).get("assets", [])}
        pat = re.compile(rf"^ffmpeg-n(\d+)\.(\d+)-latest-{plat}-gpl-\d+\.\d+\.{re.escape(ext)}$")
        stable = sorted(((int(m.group(1)), int(m.group(2)), n) for n in assets if (m := pat.match(n))),
                        reverse=True)
        names += [assets[n] for _, _, n in stable[:2]]
    except Exception:
        pass
    names.append(_BTBN_DL + master)     # always-available rolling build as a fallback
    if system == "Windows":
        names.append("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip")
    return names


def _fetch(url: str, dest: Path, on_progress: ProgressCB, cancel: threading.Event) -> None:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            if cancel.is_set():
                raise EngineError("Download cancelled.")
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total:
                on_progress(got / total, f"Downloading ffmpeg… {got / 1e6:.0f} / {total / 1e6:.0f} MB")
            else:
                on_progress(0.0, f"Downloading ffmpeg… {got / 1e6:.0f} MB")


def extract_ffmpeg_binaries(archive: Path, dest: Path) -> None:
    """Pull just ffmpeg and ffprobe out of a release archive into dest."""
    import tarfile
    import zipfile
    suffix = ".exe" if os.name == "nt" else ""
    wanted = {"ffmpeg" + suffix, "ffprobe" + suffix}
    dest.mkdir(parents=True, exist_ok=True)
    found = set()

    def save(name: str, fileobj) -> None:
        part = dest / (name + ".part")
        with open(part, "wb") as out:
            shutil.copyfileobj(fileobj, out)
        if os.name != "nt":
            part.chmod(0o755)
        os.replace(part, dest / name)
        found.add(name)

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for m in z.namelist():
                base = m.rsplit("/", 1)[-1]
                if base in wanted and "bin/" in m:
                    with z.open(m) as fo:
                        save(base, fo)
    else:
        with tarfile.open(archive) as t:
            for m in t.getmembers():
                base = m.name.rsplit("/", 1)[-1]
                if m.isfile() and base in wanted and "bin/" in m.name:
                    fo = t.extractfile(m)
                    if fo:
                        save(base, fo)
    if found != wanted:
        raise EngineError("The downloaded archive didn't contain ffmpeg and ffprobe.")


def download_ffmpeg(on_progress: ProgressCB, cancel: threading.Event) -> Tools:
    """Download a known-good ffmpeg into ~/.trueframe/ffmpeg and return verified Tools."""
    errors = []
    tmp = Path(tempfile.mkdtemp(prefix="trueframe_dl_"))
    try:
        for url in _download_candidates():
            if cancel.is_set():
                raise EngineError("Download cancelled.")
            try:
                archive = tmp / ("dl.tar.xz" if url.endswith(".tar.xz") else "dl.zip")
                _fetch(url, archive, on_progress, cancel)
                on_progress(1.0, "Installing…")
                extract_ffmpeg_binaries(archive, MANAGED_DIR)
                on_progress(1.0, "Testing the new ffmpeg…")
                tools = Tools.detect(str(MANAGED_DIR))
                problems = tools.check()
                if problems:
                    errors.append(f"{url.rsplit('/', 1)[-1]}: {problems[0]}")
                    continue
                on_progress(1.0, "Checking for hardware encoders…")
                tools.probe_hw()
                return tools
            except EngineError as exc:
                if cancel.is_set():
                    raise
                errors.append(f"{url.rsplit('/', 1)[-1]}: {exc}")
            except Exception as exc:
                errors.append(f"{url.rsplit('/', 1)[-1]}: {exc}")
        raise EngineError("Couldn't download a working ffmpeg (check your internet connection).\n"
                          + "\n".join(errors[-3:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------
def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def format_report(entries: list, total_elapsed: float) -> str:
    """entries: list of (source_path, RunResult). Returns plain text for the report window / file."""
    ok = [e for e in entries if e[1].ok]
    bad = [e for e in entries if not e[1].ok and not e[1].cancelled]
    cancelled = [e for e in entries if e[1].cancelled]
    head = f"{len(ok)} converted"
    if bad:
        head += f", {len(bad)} failed"
    if cancelled:
        head += f", {len(cancelled)} cancelled"
    lines = [f"{APP_NAME} report", "=" * 60, f"{head}  ·  total time {fmt_time(total_elapsed)}", ""]
    for i, (src, res) in enumerate(entries, 1):
        name = Path(src).name
        if res.cancelled:
            lines += [f"[{i}] {name}  –  cancelled", ""]
            continue
        if not res.ok:
            lines += [f"[{i}] {name}  –  FAILED", f"    {res.message.strip().splitlines()[0] if res.message.strip() else 'unknown error'}", ""]
            continue
        r = res.report
        lines.append(f"[{i}] {name}  –  done")
        lines.append(f"    Operation : {r['operation']}")
        if r["kind"] == "pal":
            lines.append(f"    Frame rate: {r['in_fps']} → {r['out_fps']} fps  (speed {r['speed_pct']:+.2f}%)")
            lines.append(f"    Length    : {fmt_time(r['in_duration'])} → {fmt_time(r['out_duration'])}"
                         f"  ({'+' if r['out_duration'] >= r['in_duration'] else '-'}"
                         f"{fmt_time(abs(r['out_duration'] - r['in_duration']))})")
            lines.append(f"    Frames    : {r['frames_out']:,} (none added or removed)")
        else:
            lines.append(f"    Frame rate: {r['in_fps']} → {r['out_fps']} fps")
            lines.append(f"    Length    : {fmt_time(r['in_duration'])} (unchanged, audio stays in sync)")
            removed = max(0, r["frames_in_est"] - r["frames_out"])
            pct = (removed / r["frames_in_est"] * 100) if r["frames_in_est"] else 0
            lines.append(f"    Frames    : ≈{r['frames_in_est']:,} in → {r['frames_out']:,} out "
                         f"(≈{removed:,} duplicates removed, {pct:.1f}%)")
        lines.append(f"    Video     : {r['encoder']}")
        lines.append(f"    Audio     : {r['audio']}")
        lines.append(f"    Subtitles : {r['subs']}")
        lines.append(f"    Size      : {fmt_size(r['in_size'])} → {fmt_size(r['out_size'])}")
        lines.append(f"    Time taken: {fmt_time(r['elapsed'])}")
        lines.append(f"    Saved to  : {r['out_path']}")
        for n in r["notes"]:
            lines.append(f"    Note      : {n}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------
# Output naming
# --------------------------------------------------------------------------
def make_out_path(src: str, st: Settings) -> str:
    p = Path(src)
    out_dir = Path(st.out_dir) if st.out_dir else p.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = "." + st.container if st.vcodec != "ffv1" else ".mkv"
    out_dir = out_dir.resolve()
    cand = out_dir / f"{p.stem}{st.suffix}{ext}"
    same_as_src = cand.resolve() == p.resolve()
    if (cand.exists() and not st.overwrite) or same_as_src:
        n = 2
        while True:
            alt = out_dir / f"{p.stem}{st.suffix} ({n}){ext}"
            if not alt.exists():
                return str(alt)
            n += 1
    return str(cand)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------
@dataclass
class RunResult:
    ok: bool
    cancelled: bool
    out_path: str
    message: str
    notes: list = field(default_factory=list)
    report: dict = field(default_factory=dict)


ProgressCB = Callable[[float, str], None]     # fraction 0..1, text
LogCB = Callable[[str], None]


def run_job(job: Job, tools: Tools, on_progress: ProgressCB, on_log: LogCB,
            cancel: threading.Event) -> RunResult:
    tmp = tempfile.mkdtemp(prefix="trueframe_")
    proc = None
    t0 = time.monotonic()
    frames_out = 0
    try:
        plan = build_plan(job, tools, tmp)
        for n in plan.notes:
            on_log(f"Note: {n}")
        on_log(f"{plan.operation.title}: {plan.operation.detail}")

        for step in plan.prep:
            if cancel.is_set():
                return RunResult(False, True, job.out_path, "Cancelled")
            on_progress(0.0, step.description + "…")
            on_log(step.description)
            r = _run(step.cmd, timeout=600)
            if r.returncode != 0:
                raise EngineError(f"{step.description} failed:\n{r.stderr.strip()}")
            if step.retime_path:
                retime_file(step.retime_path, step.retime_factor)

        on_log("ffmpeg: " + describe_command(plan.cmd))
        proc = subprocess.Popen(
            plan.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", cwd=plan.cwd,
            creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
        err_lines: list[str] = []

        def pump_err():
            for line in proc.stderr:
                line = line.rstrip()
                if line:
                    err_lines.append(line)
                    on_log(line)

        t = threading.Thread(target=pump_err, daemon=True)
        t.start()

        speed = ""
        total = max(plan.out_duration, 0.001)
        out_time = 0.0
        for line in proc.stdout:
            if cancel.is_set():
                proc.terminate()
                break
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    out_time = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
            elif line.startswith("frame="):
                try:
                    frames_out = int(line.split("=", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("speed="):
                speed = line.split("=", 1)[1].strip()
            elif line.startswith("progress="):
                frac = min(out_time / total, 0.999)
                eta = ""
                try:
                    sp = float(speed.rstrip("x"))
                    if sp > 0:
                        eta = f" · ETA {fmt_time((total - out_time) / sp)}"
                except ValueError:
                    pass
                on_progress(frac, f"{frac * 100:.0f}%  ({speed or '…'}){eta}")
        proc.wait()
        t.join(timeout=2)

        if cancel.is_set():
            _silent_remove(job.out_path)
            return RunResult(False, True, job.out_path, "Cancelled", plan.notes)
        if proc.returncode != 0:
            _silent_remove(job.out_path)
            tail = "\n".join(err_lines[-6:]) or f"ffmpeg exited with code {proc.returncode}"
            if job.settings.vcodec in HW_ENCODERS:
                tail = (f"The hardware encoder ({HW_ENCODERS[job.settings.vcodec]}) failed. Your graphics card "
                        "or driver may not support it - choose a software encoder (x264 / x265) and try again.\n"
                        + tail)
            raise EngineError(tail)
        on_progress(1.0, "100%")
        op, info = plan.operation, job.info
        report = dict(
            name=Path(info.path).name, out_path=job.out_path, operation=op.title, detail=op.detail,
            kind=op.kind, in_fps=fmt_rate(op.in_fps),
            out_fps=fmt_rate(op.out_fps) if op.out_fps else "variable",
            speed_pct=((1 / float(op.factor)) - 1) * 100 if op.kind == "pal" else 0.0,
            in_duration=info.duration, out_duration=plan.out_duration,
            frames_out=frames_out, frames_in_est=round(info.duration * float(op.in_fps)),
            in_size=info.size, out_size=(os.path.getsize(job.out_path) if os.path.exists(job.out_path) else 0),
            elapsed=time.monotonic() - t0, **plan.summary, notes=list(plan.notes))
        return RunResult(True, False, job.out_path, "Done", plan.notes, report)
    except EngineError as exc:
        return RunResult(False, False, job.out_path, str(exc))
    except Exception as exc:  # pragma: no cover - defensive
        return RunResult(False, False, job.out_path, f"Unexpected error: {exc}")
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def _silent_remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def default_selection(info: MediaInfo) -> tuple[list, list, Optional[int]]:
    """Everything on by default; burn-in defaults to forced > default > first text track."""
    audio = [a.index for a in info.audio]
    subs = [s.index for s in info.subs]
    burn = None
    if info.subs:
        pick = next((s for s in info.subs if s.forced), None) \
            or next((s for s in info.subs if s.default), None) or info.subs[0]
        burn = pick.index
    return audio, subs, burn
