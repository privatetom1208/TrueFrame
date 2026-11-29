"""
TrueFrame – restore PAL / NTSC video to its original film frame rate.

Run:   python trueframe.py
Needs: customtkinter, Pillow, and ffmpeg + ffprobe (on PATH or in ./bin).
Optional: tkinterdnd2 for drag & drop.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk
from PIL import Image, ImageTk

import engine as E

try:  # optional drag & drop
    from tkinterdnd2 import DND_FILES, TkinterDnD

    class _Base(ctk.CTk, TkinterDnD.DnDWrapper):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.TkdndVersion = TkinterDnD._require(self)

    HAVE_DND = True
except Exception:  # pragma: no cover
    _Base = ctk.CTk
    HAVE_DND = False

# ---- palette taken from the TrueFrame icon -------------------------------
BG = "#2a2c38"
CARD = "#393c4b"
CARD_HI = "#4a4e63"
MID = "#636880"
ACCENT = "#6874ec"
ACCENT_HI = "#8590ff"
GREEN = "#2eac3a"
GREEN_HI = "#3fc84c"
RED = "#e0524f"
TEXT = "#e8e9f2"
MUTED = "#a3a7bd"

SETTINGS_FILE = Path.home() / ".trueframe" / "settings.json"

MODE_LABELS = {"Auto-detect": "auto", "PAL → Film": "pal", "NTSC → Film": "ntsc"}
NTSC_LABELS = {
    "Inverse telecine (best for DVDs)": "ivtc",
    "Drop duplicate frames (1 in 5)": "decimate",
    "Drop all duplicates (variable rate)": "mpdecimate",
}
CONTAINERS = ["mkv", "mp4", "mov"]
PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
ACODEC_LABELS = {"Auto (copy if possible)": "auto", "AAC": "aac", "AC-3": "ac3",
                 "FLAC (lossless)": "flac", "Opus": "libopus"}
VCODEC_LABELS = {"H.264 (x264)": "libx264", "H.265 / HEVC (x265)": "libx265", "FFV1 (lossless, MKV)": "ffv1"}
HW_LABELS = {label: code for code, label in E.HW_ENCODERS.items()}   # only offered when verified to work
ALL_VCODEC_LABELS = {**VCODEC_LABELS, **HW_LABELS}


@dataclass
class Item:
    path: str
    info: Optional[E.MediaInfo] = None
    error: str = ""
    status: str = "Queued"
    audio_sel: set = field(default_factory=set)
    sub_sel: set = field(default_factory=set)
    burn_idx: Optional[int] = None
    ext_subs: list = field(default_factory=list)
    row: Optional[ctk.CTkFrame] = None
    status_lbl: Optional[ctk.CTkLabel] = None


class TrueFrameApp(_Base):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("TrueFrame")
        self.geometry("1180x780")
        self.minsize(1040, 700)
        self.configure(fg_color=BG)
        self._set_icon()

        self.tools: Optional[E.Tools] = None
        self.items: list[Item] = []
        self.sel: Optional[Item] = None
        self.events: "queue.Queue" = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.cancel_evt = threading.Event()
        self.prefs = self._load_prefs()
        self.busy = False
        self.tool_problems: list = []
        self.dl_busy = False
        self.dl_cancel = threading.Event()
        self.run_results: list = []
        self.run_started = 0.0
        self.last_report = ""

        self._build_header()
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        body.grid_columnconfigure(0, weight=0, minsize=380)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        self._build_queue(body)
        self._build_tabs(body)
        self._build_bottom()
        self._apply_prefs()

        if HAVE_DND:
            try:
                self.drop_target_register(DND_FILES)
                self.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                pass

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)
        self.after(200, self._init_tools)

    # ------------------------------------------------------------------ setup
    def _set_icon(self):
        ico = E.resource_path("assets", "TrueFrame.ico")
        png = E.resource_path("assets", "logo.png")
        try:
            if os.name == "nt":
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TrueFrame.App")
                # CustomTkinter overrides the icon shortly after start-up, so set it afterwards
                self.after(250, lambda: self.iconbitmap(str(ico)))
            else:
                self._icon_img = ImageTk.PhotoImage(Image.open(png).resize((256, 256)))
                self.iconphoto(True, self._icon_img)
        except Exception:
            pass

    def _load_prefs(self) -> dict:
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_prefs(self):
        try:
            st = self._read_settings()
            data = st.as_dict()
            data["ffmpeg_dir"] = self.prefs.get("ffmpeg_dir", "")
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _init_tools(self):
        """Find ffmpeg; if it's missing or can't do the job, offer to download a working one."""
        try:
            self.tools = E.Tools.detect(self.prefs.get("ffmpeg_dir", ""))
        except E.EngineError as exc:
            self.tools = None
            if messagebox.askyesno(
                    "ffmpeg needed",
                    f"{exc}\n\nTrueFrame uses ffmpeg to do the conversion.\n"
                    f"Download a compatible version now? (about 100 MB, saved to:\n{E.MANAGED_DIR}\n"
                    "nothing else on your PC is changed)"):
                self._download_ffmpeg()
            else:
                self._set_status("ffmpeg not found – use Output → Download ffmpeg.", RED)
            return
        self._log(f"Using {self.tools.version}")
        self._refresh_codec_menus()
        self._start_tool_check(self.tools)

    def _start_tool_check(self, tools: "E.Tools"):
        def check():   # runs real test encodes, so keep it off the UI thread
            problems = tools.check()
            tools.probe_hw()
            self.events.put(("toolcheck", tools, problems))

        threading.Thread(target=check, daemon=True).start()

    def _offer_download(self, problems: list):
        text = "\n".join("• " + p for p in problems)
        if messagebox.askyesno(
                "ffmpeg isn't compatible",
                f"The ffmpeg TrueFrame found has problems:\n\n{text}\n\n"
                f"Download a compatible version now? (about 100 MB, saved to:\n{E.MANAGED_DIR}\n"
                "your own ffmpeg is not touched)"):
            self._download_ffmpeg()

    def _download_ffmpeg(self):
        if self.dl_busy or self.busy:
            return
        self.dl_busy = True
        self.dl_cancel.clear()
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.set(0)
        self._set_status("Contacting download server…", TEXT)

        def work():
            try:
                t = E.download_ffmpeg(
                    lambda f, txt: self.events.put(("dlprogress", f, txt)), self.dl_cancel)
                self.events.put(("dldone", t, ""))
            except E.EngineError as exc:
                self.events.put(("dldone", None, str(exc)))
            except Exception as exc:  # pragma: no cover
                self.events.put(("dldone", None, f"Unexpected error: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------------- header
    def _build_header(self):
        h = ctk.CTkFrame(self, fg_color="transparent")
        h.pack(fill="x", padx=18, pady=(14, 10))
        try:
            img = ctk.CTkImage(Image.open(E.resource_path("assets", "logo.png")), size=(58, 58))
            ctk.CTkLabel(h, image=img, text="").pack(side="left")
        except Exception:
            pass
        t = ctk.CTkFrame(h, fg_color="transparent")
        t.pack(side="left", padx=12)
        ctk.CTkLabel(t, text="TrueFrame", font=ctk.CTkFont(size=26, weight="bold"),
                     text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(t, text="Restore PAL and NTSC video to its original film frame rate",
                     text_color=MUTED).pack(anchor="w")
        ctk.CTkLabel(h, text=f"v{E.APP_VERSION}", text_color=MUTED).pack(side="right")

    # ------------------------------------------------------------------ queue
    def _build_queue(self, parent):
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14)
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        card.grid_rowconfigure(2, weight=1)
        card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(card, text="Files", font=ctk.CTkFont(size=16, weight="bold"),
                     text_color=TEXT).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 2))
        hint = "Drop video files here or use Add" if HAVE_DND else "Use Add to choose video files"
        ctk.CTkLabel(card, text=hint, text_color=MUTED).grid(row=1, column=0, sticky="w", padx=16)

        self.list_frame = ctk.CTkScrollableFrame(card, fg_color=BG, corner_radius=10)
        self.list_frame.grid(row=2, column=0, sticky="nsew", padx=12, pady=10)
        self.empty_lbl = ctk.CTkLabel(self.list_frame, text="No files yet", text_color=MUTED)
        self.empty_lbl.pack(pady=30)

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 12))
        for i in range(4):
            btns.grid_columnconfigure(i, weight=1)
        self._btn(btns, "Add files", self._add_files_dialog).grid(row=0, column=0, padx=3, sticky="ew")
        self._btn(btns, "Add folder", self._add_folder_dialog, secondary=True).grid(row=0, column=1, padx=3, sticky="ew")
        self._btn(btns, "Remove", self._remove_selected, secondary=True).grid(row=0, column=2, padx=3, sticky="ew")
        self._btn(btns, "Clear", self._clear, secondary=True).grid(row=0, column=3, padx=3, sticky="ew")

    def _btn(self, parent, text, cmd, secondary=False, **kw):
        return ctk.CTkButton(
            parent, text=text, command=cmd, corner_radius=8, height=34,
            fg_color=CARD_HI if secondary else ACCENT,
            hover_color=MID if secondary else ACCENT_HI, text_color=TEXT, **kw)

    # ------------------------------------------------------------------- tabs
    def _build_tabs(self, parent):
        self.tabs = ctk.CTkTabview(
            parent, fg_color=CARD, corner_radius=14,
            segmented_button_fg_color=BG, segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_HI,
            segmented_button_unselected_color=BG, segmented_button_unselected_hover_color=CARD_HI,
            text_color=TEXT)
        self.tabs.grid(row=0, column=1, sticky="nsew")
        for name in ("Convert", "Video & Audio", "Subtitles", "Output"):
            self.tabs.add(name)
            self.tabs.tab(name).grid_columnconfigure(0, weight=1)
        self._tab_convert(self.tabs.tab("Convert"))
        self._tab_video_audio(self.tabs.tab("Video & Audio"))
        self._tab_subs(self.tabs.tab("Subtitles"))
        self._tab_output(self.tabs.tab("Output"))

    def _section(self, parent, title, row):
        f = ctk.CTkFrame(parent, fg_color=BG, corner_radius=10)
        f.grid(row=row, column=0, sticky="ew", padx=6, pady=6)
        f.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(f, text=title, font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=TEXT).grid(row=0, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 4))
        return f

    def _row_label(self, f, text, r):
        ctk.CTkLabel(f, text=text, text_color=MUTED).grid(row=r, column=0, sticky="w", padx=14, pady=5)

    def _seg(self, parent, values, command=None):
        return ctk.CTkSegmentedButton(
            parent, values=values, command=command, fg_color=CARD, selected_color=ACCENT,
            selected_hover_color=ACCENT_HI, unselected_color=CARD, unselected_hover_color=CARD_HI,
            text_color=TEXT)

    def _menu(self, parent, values, command=None, width=230):
        return ctk.CTkOptionMenu(parent, values=values, command=command, width=width,
                                 fg_color=CARD_HI, button_color=MID, button_hover_color=ACCENT,
                                 text_color=TEXT, dropdown_fg_color=CARD)

    def _tab_convert(self, tab):
        info = self._section(tab, "Selected file", 0)
        self.info_lbl = ctk.CTkLabel(info, text="Add a file to get started.", text_color=TEXT,
                                     justify="left", anchor="w", wraplength=640)
        self.info_lbl.grid(row=1, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 4))
        self.op_lbl = ctk.CTkLabel(info, text="", text_color=GREEN_HI, justify="left", anchor="w",
                                   wraplength=640, font=ctk.CTkFont(weight="bold"))
        self.op_lbl.grid(row=2, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 10))

        mode = self._section(tab, "What should TrueFrame do?", 1)
        self.mode_seg = self._seg(mode, list(MODE_LABELS), command=lambda _: self._settings_changed())
        self.mode_seg.set("Auto-detect")
        self.mode_seg.grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 6))
        ctk.CTkLabel(
            mode, justify="left", anchor="w", text_color=MUTED, wraplength=640,
            text="PAL → Film slows 25 fps video (and its audio, subtitles and chapters) back down.\n"
                 "NTSC → Film removes the duplicate frames added by 3:2 pulldown, giving 23.976 fps."
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 10))

        pal = self._section(tab, "PAL → Film options", 2)
        self._row_label(pal, "Target frame rate", 1)
        self.film_seg = self._seg(pal, ["23.976 fps", "24 fps"], command=lambda _: self._settings_changed())
        self.film_seg.set("23.976 fps")
        self.film_seg.grid(row=1, column=1, sticky="w", padx=6)
        self._row_label(pal, "Audio", 2)
        self.pitch_seg = self._seg(pal, ["Original pitch (resample)", "Keep pitch (time-stretch)"],
                                   command=lambda _: self._settings_changed())
        self.pitch_seg.set("Original pitch (resample)")
        self.pitch_seg.grid(row=2, column=1, sticky="w", padx=6)
        self.deint_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(pal, text="Deinterlace video (only if the source looks combed)",
                        variable=self.deint_var, fg_color=ACCENT, hover_color=ACCENT_HI,
                        text_color=TEXT, command=self._settings_changed
                        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=14, pady=(4, 12))

        ntsc = self._section(tab, "NTSC → Film options", 3)
        self._row_label(ntsc, "Method", 1)
        self.ntsc_menu = self._menu(ntsc, list(NTSC_LABELS), command=lambda _: self._settings_changed(), width=300)
        self.ntsc_menu.set("Inverse telecine (best for DVDs)")
        self.ntsc_menu.grid(row=1, column=1, sticky="w", padx=6)
        self._row_label(ntsc, "Field order", 2)
        self.field_menu = self._menu(ntsc, ["Auto", "Top field first", "Bottom field first"], width=300)
        self.field_menu.set("Auto")
        self.field_menu.grid(row=2, column=1, sticky="w", padx=6, pady=(0, 12))

    def _tab_video_audio(self, tab):
        v = self._section(tab, "Video encoding", 0)
        self._row_label(v, "Codec", 1)
        self.vcodec_menu = self._menu(v, list(VCODEC_LABELS), command=lambda _: self._codec_changed())
        self.vcodec_menu.set("H.264 (x264)")
        self.vcodec_menu.grid(row=1, column=1, sticky="w", padx=6)
        self._row_label(v, "Quality (CRF)", 2)
        qf = ctk.CTkFrame(v, fg_color="transparent")
        qf.grid(row=2, column=1, sticky="w", padx=6)
        self.crf_slider = ctk.CTkSlider(qf, from_=10, to=30, number_of_steps=20, width=240,
                                        progress_color=ACCENT, button_color=ACCENT_HI,
                                        command=lambda x: self.crf_lbl.configure(text=f"{int(x)}  (lower = better)"))
        self.crf_slider.set(18)
        self.crf_slider.pack(side="left")
        self.crf_lbl = ctk.CTkLabel(qf, text="18  (lower = better)", text_color=MUTED)
        self.crf_lbl.pack(side="left", padx=10)
        self._row_label(v, "Speed / preset", 3)
        self.preset_menu = self._menu(v, PRESETS)
        self.preset_menu.set("medium")
        self.preset_menu.grid(row=3, column=1, sticky="w", padx=6)
        self._row_label(v, "Container", 4)
        self.container_seg = self._seg(v, ["MKV", "MP4", "MOV"])
        self.container_seg.set("MKV")
        self.container_seg.grid(row=4, column=1, sticky="w", padx=6)
        self.vhint_lbl = ctk.CTkLabel(v, text="", text_color=MUTED, wraplength=620, justify="left", anchor="w")
        self.vhint_lbl.grid(row=5, column=0, columnspan=3, sticky="w", padx=14, pady=(2, 12))

        a = self._section(tab, "Audio", 1)
        self._row_label(a, "Codec", 1)
        self.acodec_menu = self._menu(a, list(ACODEC_LABELS))
        self.acodec_menu.set("Auto (copy if possible)")
        self.acodec_menu.grid(row=1, column=1, sticky="w", padx=6)
        ctk.CTkLabel(a, text="PAL → Film always re-encodes audio (AAC by default). NTSC → Film copies it untouched.",
                     text_color=MUTED, wraplength=620, justify="left", anchor="w"
                     ).grid(row=2, column=0, columnspan=3, sticky="w", padx=14, pady=(2, 6))
        ctk.CTkLabel(a, text="Audio tracks to keep (selected file)", text_color=MUTED
                     ).grid(row=3, column=0, columnspan=3, sticky="w", padx=14)
        self.audio_list = ctk.CTkScrollableFrame(a, fg_color=CARD, height=120)
        self.audio_list.grid(row=4, column=0, columnspan=3, sticky="ew", padx=12, pady=(4, 12))

    def _tab_subs(self, tab):
        s = self._section(tab, "Subtitles", 0)
        self.sub_seg = self._seg(s, ["Keep as tracks", "Burn into video", "Remove"],
                                 command=lambda _: self._sub_mode_changed())
        self.sub_seg.set("Keep as tracks")
        self.sub_seg.grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 6))
        ctk.CTkLabel(
            s, text_color=MUTED, wraplength=640, justify="left", anchor="w",
            text="Subtitles stored inside the video are detected automatically. For PAL → Film they are "
                 "re-timed so they stay in sync. Image-based subtitles (PGS / VobSub) are kept in MKV and "
                 "can be burned in; MP4/MOV only hold text subtitles."
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 6))
        self.sub_list_title = ctk.CTkLabel(s, text="Subtitle tracks (selected file)", text_color=MUTED)
        self.sub_list_title.grid(row=3, column=0, columnspan=3, sticky="w", padx=14)
        self.sub_list = ctk.CTkScrollableFrame(s, fg_color=CARD, height=170)
        self.sub_list.grid(row=4, column=0, columnspan=3, sticky="ew", padx=12, pady=(4, 8))

        ext = self._section(tab, "External subtitle files", 1)
        bar = ctk.CTkFrame(ext, fg_color="transparent")
        bar.grid(row=1, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 4))
        self._btn(bar, "Add .srt / .ass …", self._add_ext_sub).pack(side="left")
        self._btn(bar, "Clear", self._clear_ext_subs, secondary=True).pack(side="left", padx=8)
        self.ext_lbl = ctk.CTkLabel(ext, text="None", text_color=MUTED, anchor="w", justify="left", wraplength=640)
        self.ext_lbl.grid(row=2, column=0, columnspan=3, sticky="ew", padx=14)
        self.retime_ext_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(ext, text="Re-time external subtitles too (when they were made for the 25 fps version)",
                        variable=self.retime_ext_var, fg_color=ACCENT, hover_color=ACCENT_HI, text_color=TEXT
                        ).grid(row=3, column=0, columnspan=3, sticky="w", padx=14, pady=(6, 12))

    def _tab_output(self, tab):
        o = self._section(tab, "Output", 0)
        self._row_label(o, "Save to", 1)
        self.outdir_var = tk.StringVar(value="")
        ctk.CTkEntry(o, textvariable=self.outdir_var, placeholder_text="Same folder as each source file",
                     fg_color=CARD, border_color=MID, text_color=TEXT).grid(row=1, column=1, sticky="ew", padx=6)
        self._btn(o, "Browse…", self._pick_outdir, secondary=True, width=90).grid(row=1, column=2, padx=(0, 12))
        self._row_label(o, "File name suffix", 2)
        self.suffix_var = tk.StringVar(value="_TrueFrame")
        ctk.CTkEntry(o, textvariable=self.suffix_var, fg_color=CARD, border_color=MID,
                     text_color=TEXT, width=200).grid(row=2, column=1, sticky="w", padx=6)
        self.overwrite_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(o, text="Overwrite existing files (otherwise a number is added)",
                        variable=self.overwrite_var, fg_color=ACCENT, hover_color=ACCENT_HI, text_color=TEXT
                        ).grid(row=3, column=0, columnspan=3, sticky="w", padx=14, pady=(6, 12))
        t = self._section(tab, "ffmpeg", 1)
        self.ffmpeg_lbl = ctk.CTkLabel(t, text="", text_color=MUTED, anchor="w")
        self.ffmpeg_lbl.grid(row=1, column=0, columnspan=2, sticky="w", padx=14, pady=(0, 6))
        bf = ctk.CTkFrame(t, fg_color="transparent")
        bf.grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 12))
        self._btn(bf, "Download / update ffmpeg", self._download_ffmpeg).pack(side="left")
        self._btn(bf, "Choose ffmpeg folder…", self._pick_ffmpeg, secondary=True).pack(side="left", padx=8)

    # ----------------------------------------------------------------- bottom
    def _build_bottom(self):
        b = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        b.pack(fill="x", padx=18, pady=(0, 16))
        b.grid_columnconfigure(0, weight=1)
        top = ctk.CTkFrame(b, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        top.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(top, progress_color=GREEN, fg_color=BG, height=14)
        self.progress.set(0)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self.start_btn = ctk.CTkButton(top, text="Convert", width=120, height=36, fg_color=GREEN,
                                       hover_color=GREEN_HI, text_color="white",
                                       font=ctk.CTkFont(weight="bold"), command=self._start)
        self.start_btn.grid(row=0, column=1)
        self.cancel_btn = ctk.CTkButton(top, text="Cancel", width=90, height=36, fg_color=CARD_HI,
                                        hover_color=RED, text_color=TEXT, state="disabled", command=self._cancel)
        self.cancel_btn.grid(row=0, column=2, padx=(8, 0))
        self.report_btn = ctk.CTkButton(top, text="Report", width=90, height=36, fg_color=CARD_HI,
                                        hover_color=ACCENT, text_color=TEXT, state="disabled",
                                        command=self._show_report)
        self.report_btn.grid(row=0, column=3, padx=(8, 0))
        self.status_lbl = ctk.CTkLabel(b, text="Ready", text_color=MUTED, anchor="w")
        self.status_lbl.grid(row=1, column=0, sticky="ew", padx=16)
        self.log_box = ctk.CTkTextbox(b, height=90, fg_color=BG, text_color=MUTED, wrap="word",
                                      font=ctk.CTkFont(family="Consolas" if os.name == "nt" else "monospace", size=11))
        self.log_box.grid(row=2, column=0, sticky="ew", padx=12, pady=(4, 12))
        self.log_box.configure(state="disabled")

    # -------------------------------------------------------- prefs <-> widgets
    def _apply_prefs(self):
        p = self.prefs
        if not p:
            return
        try:
            inv = lambda d, v: next((k for k, x in d.items() if x == v), None)
            if (k := inv(MODE_LABELS, p.get("mode"))): self.mode_seg.set(k)
            self.film_seg.set("24 fps" if p.get("film_rate") == "24" else "23.976 fps")
            self.pitch_seg.set("Keep pitch (time-stretch)" if p.get("audio_pitch") == "keep" else "Original pitch (resample)")
            self.deint_var.set(bool(p.get("deinterlace")))
            if (k := inv(NTSC_LABELS, p.get("ntsc_method"))): self.ntsc_menu.set(k)
            if (k := inv(ALL_VCODEC_LABELS, p.get("vcodec"))): self.vcodec_menu.set(k)
            self.crf_slider.set(int(p.get("crf", 18)))
            self.crf_lbl.configure(text=f"{int(p.get('crf', 18))}  (lower = better)")
            if p.get("preset") in PRESETS: self.preset_menu.set(p["preset"])
            self.container_seg.set(str(p.get("container", "mkv")).upper())
            if (k := inv(ACODEC_LABELS, p.get("acodec"))): self.acodec_menu.set(k)
            self.sub_seg.set({"keep": "Keep as tracks", "burn": "Burn into video", "none": "Remove"}.get(p.get("sub_mode"), "Keep as tracks"))
            self.retime_ext_var.set(bool(p.get("retime_external_subs", True)))
            self.outdir_var.set(p.get("out_dir", ""))
            self.suffix_var.set(p.get("suffix", "_TrueFrame"))
            self.overwrite_var.set(bool(p.get("overwrite", False)))
            self._codec_changed()
        except Exception:
            pass

    def _read_settings(self) -> E.Settings:
        order = {"Auto": "auto", "Top field first": "tff", "Bottom field first": "bff"}[self.field_menu.get()]
        sub_mode = {"Keep as tracks": "keep", "Burn into video": "burn", "Remove": "none"}[self.sub_seg.get()]
        return E.Settings(
            mode=MODE_LABELS[self.mode_seg.get()],
            film_rate="24" if self.film_seg.get().startswith("24") else "23.976",
            ntsc_method=NTSC_LABELS[self.ntsc_menu.get()],
            field_order=order,
            audio_pitch="keep" if self.pitch_seg.get().startswith("Keep") else "resample",
            deinterlace=self.deint_var.get(),
            vcodec=ALL_VCODEC_LABELS.get(self.vcodec_menu.get(), "libx264"),
            crf=int(self.crf_slider.get()), preset=self.preset_menu.get(),
            container=self.container_seg.get().lower(),
            acodec=ACODEC_LABELS[self.acodec_menu.get()],
            sub_mode=sub_mode, retime_external_subs=self.retime_ext_var.get(),
            out_dir=self.outdir_var.get().strip(), suffix=self.suffix_var.get(),
            overwrite=self.overwrite_var.get(),
        )

    def _refresh_codec_menus(self):
        if not self.tools:
            return
        avail = {k: v for k, v in VCODEC_LABELS.items() if self.tools.has_encoder(v)}
        avail.update({k: v for k, v in HW_LABELS.items() if v in self.tools.hw_ok})
        if avail:
            self.vcodec_menu.configure(values=list(avail))
            if self.vcodec_menu.get() not in avail:
                self.vcodec_menu.set(next(iter(avail)))
        aav = {k: v for k, v in ACODEC_LABELS.items() if v == "auto" or self.tools.has_encoder(v)}
        self.acodec_menu.configure(values=list(aav))
        if self.acodec_menu.get() not in aav:
            self.acodec_menu.set("Auto (copy if possible)")
        self.ffmpeg_lbl.configure(text=f"{self.tools.version}\n{self.tools.ffmpeg}")
        self._codec_changed()

    def _codec_changed(self):
        name = self.vcodec_menu.get()
        lossless = name.startswith("FFV1")
        hw = name in HW_LABELS
        if lossless:
            self.container_seg.set("MKV")
        state = "disabled" if lossless else "normal"
        self.crf_slider.configure(state=state)
        self.preset_menu.configure(state="disabled" if (lossless or hw) else "normal")
        self.vhint_lbl.configure(text=(
            "Lossless: huge files, no quality loss. MKV only." if lossless else
            "Hardware encoding is much faster. Files are a bit larger than x264/x265 at the same quality "
            "(the speed preset doesn't apply)." if hw else ""))

    def _settings_changed(self):
        self._show_selected()

    def _sub_mode_changed(self):
        self._build_track_lists()

    # ------------------------------------------------------------------ files
    def _add_files_dialog(self):
        exts = " ".join("*" + e for e in E.VIDEO_EXTS)
        paths = filedialog.askopenfilenames(
            title="Choose video files",
            filetypes=[("Video files", exts), ("All files", "*.*")])
        self._add_paths(list(paths))

    def _add_folder_dialog(self):
        d = filedialog.askdirectory(title="Choose a folder of videos")
        if d:
            paths = [str(p) for p in sorted(Path(d).rglob("*")) if p.suffix.lower() in E.VIDEO_EXTS]
            if not paths:
                messagebox.showinfo("TrueFrame", "No video files found in that folder.")
            self._add_paths(paths)

    def _on_drop(self, event):
        paths = []
        for p in self.tk.splitlist(event.data):
            pp = Path(p)
            if pp.is_dir():
                paths += [str(x) for x in sorted(pp.rglob("*")) if x.suffix.lower() in E.VIDEO_EXTS]
            else:
                paths.append(str(pp))
        self._add_paths(paths)

    def _add_paths(self, paths: list):
        if not self.tools:
            self._init_tools()
            if not self.tools:
                return
        known = {os.path.abspath(i.path) for i in self.items}
        new = [os.path.abspath(p) for p in paths if os.path.abspath(p) not in known]
        if not new:
            return
        self._set_status(f"Reading {len(new)} file(s)…", MUTED)

        def work():
            for p in new:
                it = Item(path=p)
                try:
                    it.info = E.probe(p, self.tools)
                    a, s, b = E.default_selection(it.info)
                    it.audio_sel, it.sub_sel, it.burn_idx = set(a), set(s), b
                except E.EngineError as exc:
                    it.error = str(exc)
                    it.status = "Unreadable"
                self.events.put(("added", it))
            self.events.put(("status", "Ready", MUTED))

        threading.Thread(target=work, daemon=True).start()

    def _remove_selected(self):
        if self.busy or not self.sel:
            return
        self.items.remove(self.sel)
        self.sel = self.items[0] if self.items else None
        self._rebuild_rows()
        self._show_selected()

    def _clear(self):
        if self.busy:
            return
        self.items.clear()
        self.sel = None
        self._rebuild_rows()
        self._show_selected()

    def _rebuild_rows(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        if not self.items:
            self.empty_lbl = ctk.CTkLabel(self.list_frame, text="No files yet", text_color=MUTED)
            self.empty_lbl.pack(pady=30)
            return
        for it in self.items:
            self._make_row(it)

    def _make_row(self, it: Item):
        row = ctk.CTkFrame(self.list_frame, fg_color=CARD_HI if it is self.sel else CARD, corner_radius=8)
        row.pack(fill="x", pady=3, padx=2)
        row.grid_columnconfigure(0, weight=1)
        name = ctk.CTkLabel(row, text=Path(it.path).name, anchor="w", text_color=TEXT)
        name.grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 0))
        sub = ""
        if it.info:
            sub = f"{it.info.kind} · {E.fmt_rate(it.info.video.fps)} fps · {E.fmt_time(it.info.duration)}"
        it.status_lbl = ctk.CTkLabel(row, text=(sub + "  ·  " if sub else "") + it.status,
                                     anchor="w", text_color=MUTED, font=ctk.CTkFont(size=11))
        it.status_lbl.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))
        it.row = row
        for w in (row, name, it.status_lbl):
            w.bind("<Button-1>", lambda _e, i=it: self._select(i))

    def _update_row_status(self, it: Item, text: str, color: str = MUTED):
        it.status = text
        if it.status_lbl is not None:
            sub = ""
            if it.info:
                sub = f"{it.info.kind} · {E.fmt_rate(it.info.video.fps)} fps · {E.fmt_time(it.info.duration)}  ·  "
            try:
                it.status_lbl.configure(text=sub + text, text_color=color)
            except Exception:
                pass

    def _select(self, it: Item):
        self.sel = it
        for i in self.items:
            if i.row is not None:
                i.row.configure(fg_color=CARD_HI if i is it else CARD)
        self._show_selected()

    # ------------------------------------------------------------ detail views
    def _show_selected(self):
        it = self.sel
        if not it:
            self.info_lbl.configure(text="Add a file to get started.")
            self.op_lbl.configure(text="")
            self._build_track_lists()
            return
        if not it.info:
            self.info_lbl.configure(text=f"{Path(it.path).name}\n{it.error}")
            self.op_lbl.configure(text="", text_color=RED)
            self._build_track_lists()
            return
        i, v = it.info, it.info.video
        self.info_lbl.configure(
            text=f"{Path(it.path).name}\n{v.width}×{v.height} · {E.fmt_rate(v.fps)} fps ({i.kind}) · "
                 f"{v.codec.upper()} · {E.fmt_time(i.duration)} · {len(i.audio)} audio · "
                 f"{len(i.subs)} subtitle track(s) · {i.size / 1e6:.0f} MB")
        try:
            op = E.resolve_operation(i, self._read_settings())
            txt = f"{op.title}: {op.detail}"
            if op.warnings:
                txt += "\n⚠ " + " ".join(op.warnings)
            self.op_lbl.configure(text=txt, text_color=GREEN_HI if not op.warnings else "#e6b450")
        except E.EngineError as exc:
            self.op_lbl.configure(text=str(exc), text_color="#e6b450")
        self._build_track_lists()

    def _build_track_lists(self):
        for w in self.audio_list.winfo_children():
            w.destroy()
        for w in self.sub_list.winfo_children():
            w.destroy()
        it = self.sel
        if not it or not it.info:
            ctk.CTkLabel(self.audio_list, text="–", text_color=MUTED).pack(anchor="w")
            ctk.CTkLabel(self.sub_list, text="–", text_color=MUTED).pack(anchor="w")
            return

        if not it.info.audio:
            ctk.CTkLabel(self.audio_list, text="This file has no audio.", text_color=MUTED).pack(anchor="w")
        for a in it.info.audio:
            var = tk.BooleanVar(value=a.index in it.audio_sel)
            ctk.CTkCheckBox(
                self.audio_list, text=f"#{a.pos + 1}  {a.label}", variable=var, text_color=TEXT,
                fg_color=ACCENT, hover_color=ACCENT_HI,
                command=lambda idx=a.index, v=var: self._toggle(it.audio_sel, idx, v.get())
            ).pack(anchor="w", pady=3)

        mode = self.sub_seg.get()
        if not it.info.subs:
            ctk.CTkLabel(self.sub_list, text="No subtitles found inside this file.",
                         text_color=MUTED).pack(anchor="w")
        elif mode == "Remove":
            ctk.CTkLabel(self.sub_list, text="All subtitles will be removed.", text_color=MUTED).pack(anchor="w")
        elif mode == "Burn into video":
            self.burn_var = tk.IntVar(value=it.burn_idx if it.burn_idx is not None else -1)
            for s in it.info.subs:
                ctk.CTkRadioButton(
                    self.sub_list, text=f"#{s.pos + 1}  {s.label}", variable=self.burn_var, value=s.index,
                    fg_color=ACCENT, hover_color=ACCENT_HI, text_color=TEXT,
                    command=lambda: setattr(it, "burn_idx", self.burn_var.get())
                ).pack(anchor="w", pady=3)
        else:
            for s in it.info.subs:
                var = tk.BooleanVar(value=s.index in it.sub_sel)
                kind = "image" if s.is_bitmap else "text"
                ctk.CTkCheckBox(
                    self.sub_list, text=f"#{s.pos + 1}  {s.label}  ({kind})", variable=var, text_color=TEXT,
                    fg_color=ACCENT, hover_color=ACCENT_HI,
                    command=lambda idx=s.index, v=var: self._toggle(it.sub_sel, idx, v.get())
                ).pack(anchor="w", pady=3)
        self._refresh_ext_label()

    @staticmethod
    def _toggle(target: set, idx: int, on: bool):
        (target.add if on else target.discard)(idx)

    # --------------------------------------------------------- external subs
    def _add_ext_sub(self):
        if not self.sel:
            messagebox.showinfo("TrueFrame", "Select a file in the list first.")
            return
        paths = filedialog.askopenfilenames(
            title="Choose subtitle files",
            filetypes=[("Subtitles", " ".join("*" + e for e in E.EXTERNAL_SUB_EXTS)), ("All files", "*.*")])
        for p in paths:
            self.sel.ext_subs.append(E.ExtSub(p, lang=self._guess_lang(p), title=Path(p).stem))
        self._refresh_ext_label()

    def _clear_ext_subs(self):
        if self.sel:
            self.sel.ext_subs.clear()
        self._refresh_ext_label()

    @staticmethod
    def _guess_lang(path: str) -> str:
        parts = Path(path).stem.lower().replace("_", ".").split(".")
        table = {"en": "eng", "eng": "eng", "english": "eng", "fr": "fre", "fre": "fre", "french": "fre",
                 "de": "ger", "ger": "ger", "german": "ger", "es": "spa", "spa": "spa", "spanish": "spa",
                 "it": "ita", "ita": "ita", "italian": "ita", "nl": "dut", "dut": "dut", "dutch": "dut"}
        for p in reversed(parts):
            if p in table:
                return table[p]
        return "und"

    def _refresh_ext_label(self):
        it = self.sel
        if it and it.ext_subs:
            self.ext_lbl.configure(text="\n".join(Path(e.path).name for e in it.ext_subs), text_color=TEXT)
        else:
            self.ext_lbl.configure(text="None (added per selected file)", text_color=MUTED)

    # ----------------------------------------------------------------- output
    def _pick_outdir(self):
        d = filedialog.askdirectory(title="Choose output folder")
        if d:
            self.outdir_var.set(d)

    def _pick_ffmpeg(self):
        d = filedialog.askdirectory(title="Folder containing ffmpeg and ffprobe")
        if not d:
            return
        self.prefs["ffmpeg_dir"] = d
        try:
            self.tools = E.Tools.detect(d)
            self._refresh_codec_menus()
            self._log(f"Using {self.tools.version}")
            self._start_tool_check(self.tools)
        except E.EngineError as exc:
            messagebox.showerror("TrueFrame", str(exc))

    # ------------------------------------------------------------ run / cancel
    def _start(self):
        if self.busy or self.dl_busy:
            return
        if not self.tools:
            self._init_tools()
            if not self.tools:
                return
        todo = [i for i in self.items if i.info]
        if not todo:
            messagebox.showinfo("TrueFrame", "Add at least one video file first.")
            return
        settings = self._read_settings()
        needs_ivtc = settings.mode == "ntsc" or any(i.info.kind == "NTSC" for i in todo)
        if self.tool_problems and needs_ivtc and not self.dl_busy:
            if messagebox.askyesno(
                    "ffmpeg isn't compatible",
                    "NTSC conversion needs a newer / fuller ffmpeg than the one found:\n\n"
                    + "\n".join("• " + p for p in self.tool_problems)
                    + "\n\nDownload a compatible one now?"):
                self._download_ffmpeg()
                return
        self._save_prefs()
        for i in todo:
            self._update_row_status(i, "Queued")
        self.busy = True
        self.run_results = []
        self.run_started = time.monotonic()
        self.cancel_evt.clear()
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.set(0)

        def work():
            done = failed = 0
            for n, it in enumerate(todo, 1):
                if self.cancel_evt.is_set():
                    break
                job = E.Job(
                    info=it.info, settings=settings,
                    audio_sel=[a.index for a in it.info.audio if a.index in it.audio_sel],
                    sub_sel=[s.index for s in it.info.subs if s.index in it.sub_sel],
                    burn_idx=it.burn_idx, ext_subs=list(it.ext_subs))
                try:
                    job.out_path = E.make_out_path(it.path, settings)
                except OSError as exc:
                    self.events.put(("result", it, E.RunResult(False, False, "", f"Can't write output: {exc}")))
                    failed += 1
                    continue
                self.events.put(("start", it, n, len(todo)))
                res = E.run_job(
                    job, self.tools,
                    lambda f, t, it=it, n=n, tot=len(todo): self.events.put(("progress", it, f, t, n, tot)),
                    lambda line: self.events.put(("log", line)), self.cancel_evt)
                self.events.put(("result", it, res))
                if res.ok:
                    done += 1
                elif not res.cancelled:
                    failed += 1
            self.events.put(("finished", done, failed, self.cancel_evt.is_set()))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _cancel(self):
        if self.dl_busy:
            self.dl_cancel.set()
            self._set_status("Cancelling download…", MUTED)
            return
        self.cancel_evt.set()
        self.cancel_btn.configure(state="disabled")
        self._set_status("Cancelling…", MUTED)

    # ------------------------------------------------------------------ events
    def _poll_events(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "added":
                    it = ev[1]
                    self.items.append(it)
                    if self.sel is None:
                        self.sel = it
                    self._rebuild_rows()
                    self._show_selected()
                elif kind == "status":
                    self._set_status(ev[1], ev[2])
                elif kind == "toolcheck":
                    _, tools, problems = ev
                    if tools is self.tools:
                        self._refresh_codec_menus()
                        if tools.hw_ok:
                            self._log("Hardware encoders available: " + ", ".join(
                                E.HW_ENCODERS[c] for c in E.HW_ENCODERS if c in tools.hw_ok))
                        self.tool_problems = problems
                        if problems:
                            for p in problems:
                                self._log("ffmpeg problem: " + p)
                            self._offer_download(problems)
                elif kind == "dlprogress":
                    self.progress.set(ev[1])
                    self._set_status(ev[2], TEXT)
                elif kind == "dldone":
                    _, tools, err = ev
                    self.dl_busy = False
                    self.start_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    if tools:
                        self.tools, self.tool_problems = tools, []
                        self.prefs["ffmpeg_dir"] = ""      # use the managed copy from now on
                        self._refresh_codec_menus()
                        self._log(f"Installed {tools.version}")
                        self._set_status("ffmpeg installed and tested – ready.", GREEN_HI)
                        self.progress.set(1)
                    else:
                        self._log("ERROR: " + err)
                        self._set_status("ffmpeg download failed (see log).", RED)
                        self.progress.set(0)
                        if "cancelled" not in err.lower():
                            messagebox.showerror("TrueFrame", err)
                elif kind == "log":
                    self._log(ev[1])
                elif kind == "start":
                    _, it, n, tot = ev
                    self._update_row_status(it, "Converting…", ACCENT_HI)
                    self._set_status(f"File {n} of {tot}: {Path(it.path).name}", TEXT)
                    self.progress.set(0)
                elif kind == "progress":
                    _, it, frac, text, n, tot = ev
                    self.progress.set(frac)
                    self._set_status(f"File {n} of {tot}: {Path(it.path).name} – {text}", TEXT)
                    self._update_row_status(it, f"Converting… {frac * 100:.0f}%", ACCENT_HI)
                elif kind == "result":
                    _, it, res = ev
                    self.run_results.append((it.path, res))
                    if res.ok:
                        self._update_row_status(it, "Done ✓", GREEN_HI)
                        self._log(f"Saved: {res.out_path}")
                    elif res.cancelled:
                        self._update_row_status(it, "Cancelled", MUTED)
                    else:
                        short = res.message.splitlines()[0][:70] if res.message else "Failed"
                        self._update_row_status(it, f"Failed – {short}", RED)
                        self._log("ERROR: " + res.message)
                        self._log("Tip: if this keeps happening, open Output → Download / update ffmpeg.")
                elif kind == "finished":
                    _, done, failed, cancelled = ev
                    self.busy = False
                    self.start_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    if self.run_results:
                        self.last_report = E.format_report(self.run_results, time.monotonic() - self.run_started)
                        self.report_btn.configure(state="normal")
                        self.after(150, self._show_report)
                    if cancelled:
                        self._set_status("Cancelled.", MUTED)
                    else:
                        self.progress.set(1 if not failed else self.progress.get())
                        msg = f"Finished: {done} converted" + (f", {failed} failed (see log)" if failed else "")
                        self._set_status(msg, GREEN_HI if not failed else RED)
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    # ----------------------------------------------------------------- report
    def _show_report(self):
        if not self.last_report:
            return
        win = ctk.CTkToplevel(self)
        win.title("TrueFrame – Report")
        win.geometry("820x600")
        win.configure(fg_color=BG)
        try:
            if os.name == "nt":
                win.after(250, lambda: win.iconbitmap(str(E.resource_path("assets", "TrueFrame.ico"))))
        except Exception:
            pass
        ok = sum(1 for _, r in self.run_results if r.ok)
        bad = sum(1 for _, r in self.run_results if not r.ok and not r.cancelled)
        ctk.CTkLabel(win, text="Conversion report", font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(anchor="w", padx=20, pady=(16, 0))
        ctk.CTkLabel(win, text=f"{ok} converted" + (f", {bad} failed" if bad else ""),
                     text_color=GREEN_HI if not bad else RED).pack(anchor="w", padx=20, pady=(0, 8))
        box = ctk.CTkTextbox(win, fg_color=CARD, text_color=TEXT, wrap="none",
                             font=ctk.CTkFont(family="Consolas" if os.name == "nt" else "monospace", size=12))
        box.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        box.insert("1.0", self.last_report)
        box.configure(state="disabled")
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=20, pady=(0, 16))
        outputs = [r.out_path for _, r in self.run_results if r.ok and os.path.exists(r.out_path)]
        b1 = self._btn(bar, "Show in folder", lambda: self._reveal(outputs[0]))
        b1.pack(side="left")
        if not outputs:
            b1.configure(state="disabled")
        self._btn(bar, "Save report…", self._save_report, secondary=True).pack(side="left", padx=8)
        self._btn(bar, "Close", win.destroy, secondary=True).pack(side="right")
        win.after(100, win.lift)
        win.after(150, win.focus_force)

    def _save_report(self):
        path = filedialog.asksaveasfilename(
            title="Save report", defaultextension=".txt", initialfile="TrueFrame report.txt",
            filetypes=[("Text file", "*.txt")])
        if path:
            try:
                Path(path).write_text(self.last_report, encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("TrueFrame", f"Couldn't save the report: {exc}")

    @staticmethod
    def _reveal(path: str):
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", str(Path(path).parent)])
        except Exception:
            pass

    # ---------------------------------------------------------------- helpers
    def _set_status(self, text: str, color: str = MUTED):
        self.status_lbl.configure(text=text, text_color=color)

    def _log(self, text: str):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _on_close(self):
        if self.busy and not messagebox.askyesno("TrueFrame", "A conversion is running. Cancel it and quit?"):
            return
        self.cancel_evt.set()
        self._save_prefs()
        self.destroy()


def main():
    app = TrueFrameApp()
    # files passed on the command line / "Open with"
    args = [a for a in sys.argv[1:] if os.path.isfile(a)]
    if args:
        app.after(400, lambda: app._add_paths(args))
    app.mainloop()


if __name__ == "__main__":
    main()
