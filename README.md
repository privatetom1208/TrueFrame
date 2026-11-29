# TrueFrame

<p align="center">
  <img src="assets/logo.png" alt="TrueFrame logo" width="128">
</p>

TrueFrame is an all-in-one tool that restores PAL and NTSC video to its original film frame rate.

## Features

- **PAL → Film** – Slows 25 fps down to 23.976 (or 24) fps. Audio is slowed to match (resampled = original pitch, or time-stretched = pitch kept). Embedded subtitles, external subtitles, and chapters are re-timed so everything stays in sync.
- **NTSC → Film** – Removes duplicate frames from 3:2 pulldown, giving 23.976 fps. Choose inverse telecine (recommended for DVDs), simple 1-in-5 decimation, or "drop all duplicates" (variable frame rate). Audio is copied untouched.
- **Subtitles** – Tracks inside the file are detected; keep (text or image based, e.g., PGS/VobSub in MKV), burn into the video, or remove. External `.srt`/`.ass`/`.vtt` files can be added.
- **Formats** – **In:** MKV, MP4, M4V, MOV, AVI, MPG/MPEG, VOB, TS, M2TS, MTS, WMV, ASF, FLV, WebM, OGV, 3GP, MXF, RM(VB), DV … (anything ffmpeg reads). **Out:** MKV, MP4, MOV with H.264, H.265, or lossless FFV1.
- **Hardware encoding** – Supports NVIDIA NVENC, Intel Quick Sync, AMD AMF, and Apple VideoToolbox. TrueFrame test-encodes with each one at startup and only offers the ones that really work on your PC.
- **Reports** – Generated after every run showing speed change, frames removed, sizes, audio/subtitle handling, and time taken, with options to show in folder or save as `.txt`.
- **Workflow** – Batch queue, drag & drop (with `tkinterdnd2`), progress/ETA, cancel, and remembered settings.

## Screenshots

<img src="assets/app.png" alt="App Layout" width="600">

## Running the app

1. Install Python 3.10+ and make sure Tkinter is available. On Linux, you may
   need your distribution's Tkinter package (often named `python3-tk`).
   FFmpeg is optional: install `ffmpeg` and `ffprobe` yourself, or let the app
   download a compatible build when prompted.
2. Install dependencies:
   ```text
   pip install -r requirements.txt
   ```
3. Run the application:
   ```text
   python trueframe.py
   ```

### Automatic ffmpeg setup

TrueFrame tests your `ffmpeg` when it starts. If `ffmpeg` is missing or can't perform the required conversions, it offers to download a compatible build (about 100 MB) into the app's own `_internal\ffmpeg` folder (next to the `.exe`, or an `ffmpeg` folder next to the scripts when run from source) and uses that from then on—your system `ffmpeg` is never modified. 

The automatic downloader currently uses FFmpeg builds from BtbN, with a Gyan.dev fallback on Windows. The downloaded binaries are separate third-party software and are not included in this source project. Their license terms and notices depend on the specific build; review those terms before redistributing FFmpeg with TrueFrame.

You can also do this at any time from **Output → Download / update ffmpeg** on Windows and Linux (on macOS, use `brew install ffmpeg`).

### Supported Formats

| Direction | Supported Formats / Codecs |
| --- | --- |
| **Input** | MKV, MP4, M4V, MOV, AVI, MPG/MPEG, VOB, TS, M2TS, MTS, WMV, ASF, FLV, WebM, OGV, 3GP, MXF, RM(VB), DV, and anything else `ffmpeg` reads |
| **Output Containers** | MKV, MP4, MOV |
| **Output Codecs** | H.264, H.265, or lossless FFV1 |

## Requirements

- Windows, Linux, or macOS
- Python 3.10 or newer
- `ffmpeg` and `ffprobe` (or downloaded via the app)
- Dependencies listed in `requirements.txt` (including `tkinterdnd2` for drag & drop)

## Settings and data

The app stores its remembered settings in:

```text
~/.trueframe/settings.json
```

## Before publishing a release

- Test a clean install from `requirements.txt` and launch the app on each operating system you claim to support. Record the OS and Python versions tested in the release notes.
- Try representative PAL and NTSC conversions, including audio and subtitle handling, and confirm the output plays as expected.
- This project currently has no automated test suite or packaging workflow. No prebuilt application binaries are included; add and test a separate packaging process before publishing binaries.
- `requirements.txt` specifies minimum versions, not a fully locked environment. For reproducible builds, record and maintain a lock file or constraints file from a tested environment.
- Keep downloaded FFmpeg files and local build output out of source uploads; the root `ffmpeg/`, `build/`, and `dist/` folders are ignored by Git.

## Notes

- **PAL speed-up:** 25 fps film-sourced video plays 4.17% fast. Slowing to 23.976 restores the original speed; pick 24 fps if the source was a true 24 fps film transfer.
- **Video encoding:** The conversion re-encodes video (needed to change the frame timing); a lower CRF value results in higher quality.
