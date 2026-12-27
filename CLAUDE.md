# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Standalone Windows CLI scripts (no package, no linter configured; tests in `tests/`, run `python -m pytest tests`, no camera/network/models needed; `test_ui.py` drives `static/app.js` in Chromium via playwright and is skipped without them):

- `reolink-downloader.py` — lists/downloads recordings from Reolink cameras via the local API (`reolink-aio`).
- `timelapse.py` — builds a timelapse MP4 from the downloaded motion-triggered clips using an external ffmpeg binary. Standard library only.
- Detection pipeline: `fetch_clips.py` (per-camera/stream range download) → `detect.py` (stage 1, persons/bikes/vehicles on sub-stream) → `fetch_clips.py --stream main --from-events` → `plates_scan.py` (stage 2, plates on main stream) → `viewer.py` (Flask web UI). `camsettings.py` dumps camera image/night settings (read-only).
- `clip_common.py` — shared stdlib-only helpers (config reading, camera listing with retry/split, clip download with size check, clip naming, JSONL/done files, folder locks, ffmpeg decoding, image writing).
- `cleanup.py` — manual retention command. Dry run unless `--delete`; no default period; never called by other scripts. When in doubt it keeps data, lists it and exits 1 (missing/linked folders, cameras not in the config, nothing newer than the cutoff → `--allow-empty`). Clips confirmed or corrected by hand (`labels.db`, any class except `fp`) are kept with all their data unless `--what` includes `labels`; if `labels.db` cannot be read, nothing is deleted. Dry run and `--delete` must take the same decisions. Check Windows folder aliases across all cameras and streams before deleting anything. Cleanup shares `--det-dir` and `--plates-camera` with the viewer. Keep the output root's `.viewer.json` consistent and hold the OS lock on `.labels.guard` from the database check through deletion. Queue concurrent label writes separately from cache reads. Wait up to three seconds for Cleanup to release the same lock (HTTP 409 on timeout).

The README and all user-facing output in `reolink-downloader.py` are in **German**; `timelapse.py` output/comments are in English. The newer scripts use German output/help. Keep each file's existing language when editing.

Two venvs: the repo `venv` (reolink-aio, keyring, flask) runs `reolink-downloader.py`, `fetch_clips.py`, `camsettings.py`, `viewer.py`; the ALPR venv `c:\localapps\alpr\venv` (CPU torch, ultralytics, fast-alpr, truststore; models in `c:\localapps\alpr\models`) runs `detect.py` and `plates_scan.py`. They share `clip_common.py` and `timelapse.py` (`FFMPEG`/`FFPROBE`/`FILENAME_RE`/`parse_video_start`), so all scripts must stay in the repo root.

## Commands

```bash
python -m venv venv && venv\Scripts\activate
pip install -r requirements.txt
python reolink-downloader.py --setup-password     # stores password in Windows Credential Manager (keyring service "reolink-downloader")
python reolink-downloader.py -l -d 2026-03-07 --camera cam1   # list only, no download
python reolink-downloader.py -d 2026-03-07                    # download (default with no date: yesterday)
python timelapse.py --input-dir c:\video.in --from 2026-02-12 --to 2026-02-28
```

Running the downloader requires reachable cameras listed in `config.json` and a stored password; there is no offline/mock mode. Prefer `-l` (list) for smoke-testing changes against real cameras.

## Architecture

### reolink-downloader.py
- `config.json` (next to the script) defines `cameras` (name/host/channel), a shared `username`, `output_dir`, and `stream` (`main`/`sub`). The password is never in config — only in keyring.
- Date range resolution in `main_async`: `-d` → one day; `--from/--to` → range; `-l` without date → last 90 days; otherwise yesterday.
- Queries are split per day via `_day_ranges` because the Reolink API caps results at ~200 per `request_vod_files` call; `clip_common.list_vods` halves a day further when a reply has ≥ `VOD_LIMIT` results.
- Failures of a file, day or camera are collected in `problems`, printed at the end, exit code 1.
- Downloads run **in parallel across devices** (`asyncio.gather`), sequentially within one address (camera or NVR channels). Listing runs cameras sequentially.
- Ctrl+C sets the module-level `_shutdown` flag; loops check it so the current file finishes cleanly.
- Output layout: `<output>/<cam_name>_<host_ip>/<YYYY-MM-DD>/<YYYY-MM-DD>_<HH-MM-SS>.mp4`. Sub stream: `<cam_name>_sub_<host_ip>`. Existing files are skipped unless `--force` or smaller than on the camera; clips that just ended are loaded last after a short wait (`late_clips_last`), clips still being recorded count as a problem. Short transfers raise `ClipIncomplete` (`download_clip`). A second clip with the same start second (DST change) gets the suffix `_2`. Both downloaders commit slot reservations in each target's `.recordings.db` before transferring any bytes (stream/channel, camera filename, local start second, original ISO start). Only adopt unambiguous archive files. Keep short transfers separate as `.incomplete`. A failed or ambiguous re-list leaves the clip pending and counts as a failure.

### timelapse.py
- **Coupled to the downloader's output layout**: relies on `YYYY-MM-DD` folders and the `YYYY-MM-DD_HH-MM-SS.mp4` filename (`FILENAME_RE`) to derive each clip's start timestamp without probing. The camera label for the output filename is the camera folder name without the trailing IP.
- `find_date_root` walks up to 5 levels below `--input-dir` to find the single directory containing date folders; errors if ambiguous (multiple cameras).
- Pipeline: collect first N frames per clip (timestamp = filename time + i/fps via ffprobe) → filter to `--day-start/--day-end` window (default 16:00–21:00) → `select_evenly` picks the nearest frame to target times spread evenly over the per-day windows → extract JPGs to a temp dir → ffmpeg encodes.
- Module-level constants at the top act as defaults and are **overwritten as globals in `main()`** from CLI args; helper functions read those globals rather than taking parameters.
- ffmpeg/ffprobe paths are hardcoded to `c:\localapps\ffmpeg\bin\` (`FFMPEG`, `FFPROBE`).
- Output duration defaults to 10 s per processed date unless `--duration` or `--total-frames` is given.

### viewer.py
- Flask app (`requirements-viewer.txt`), templates in `templates/`, vanilla JS/CSS in `static/` (no build step). German UI.
- Reads detection output from `<output_dir>/detections/<camera>/events.jsonl` + `plates/tracks.jsonl`, rebuilt on mtime or size change; one event per clip, filtering is client-side.
- Plate tracks (main stream) are matched to sub-stream clips by time (±10 s, filenames differ by ~2 s) and to vehicles by overlap in time and place (`assign_main_tracks`; rows without `traj` by size ratio); unmatched tracks/clips become their own entries/events. Rows carry `camera` (older ones without belong to `--plates-camera`).
- Videos served via `send_from_directory` (Range/206 + traversal protection); camera folders derived from `config.json`. Names from the URL are compared with existing subfolders/configured cameras **before** any file system access (absolute and UNC paths); image routes serve only jpg/png.
- Manual corrections (class, false positive, vehicle, plate) and static false-positive rules live in `<det-dir>/labels.db` (SQLite, stdlib); they are overlaid on the JSONL data in `apply_labels` (keyed by `track_key` = `<camera|plates[@camera]>/<clip>/<cls>/<track>`; suffixes `@v1`, `@v2` etc. distinguish reused numbers). Keep the original nine columns of `labels`. New corrections bind to the track version in `label_versions` in the same transaction. Use time estimates only for legacy labels. The client sends the displayed version for saves and resets. `resolve_labels` carries corrections of replaced/merged tracks over to the visible track; if that isn't possible, the old track stays visible, so no correction gets lost. `/api/label` changes only the fields sent. Detection outputs stay append-only JSONL. Writes are JSON-only POSTs (blocks form CSRF); `/api/events` is gzip-compressed.
- UI drilldown position is the hash key `at` (`all` | `YYYY` | `YYYY-MM` | `YYYY-MM-DD` | `YYYY-MM-DDTHH`; empty = today).
- `watchlist.json` (gitignored) maps plates to labels. Non-localhost `--host` enables an access token, persisted in keyring (`reolink-downloader` / `viewer-token`, renew with `--new-token`). Without a token only local Host headers are accepted (DNS rebinding).

### Detection pipeline
- Folder layout: sub stream in `<output_dir>/<name>_sub_<host>/`, main in `<name>_<host>/` (same as the downloader); results in `<output_dir>/detections/<camera>/` (stage 1) and `detections/plates/` (stage 2). All resumable via `done.txt` (fields: see `clip_common.read_done`; older lines have fewer). Only accept complete newline-terminated records. Preserve the last valid result when a record is damaged and let the next pass retry it. It stores the clip size, a changed size means re-evaluation; `at` links rows to their evaluation, the viewer and `--from-events` use the latest completed evaluation per class. New `done_v2.txt` entries record the size for class coverage. Keep older entries without that field valid. `append_lines` holds a short lock (`.append.lock`) because appending isn't atomic on Windows.
- Cameras serve only **one download at a time** (HTTP 503 otherwise) at ~0.8 MB/s; different cameras can run in parallel. `fetch_clips.py` writes `.part` files and skips clips still being recorded.
- `fetch_clips.py` lists all days first, then downloads; progress goes to `<output_dir>/status/<camera>_<stream>.json` (atomic replace, heartbeat every ~2 s). `viewer.py` `/api/status` adds per-day detection counts from `done.txt` and marks jobs "steht" when the heartbeat is older than 90 s.
- Main and sub filenames for the same clip differ by ~2 s → always match by time with ±10 s tolerance.
- `detect.py --classes` takes groups `person`, `bike` (bicycle+motorcycle), `vehicle` (car/bus/truck); the viewer maps classes to a `kind` via `REVIEW_CLASSES` (bike is its own kind, no plates). Output format v2 (`"v": 2`): tracks keyed by (ByteTrack id, class) because ByteTrack associates class-agnostically (a v1 track's `cls` was just its first frame's class); per-track `traj`, fragments merged (`merged`), and a verification stage (`verify`) re-checks all two-wheelers and persons with conf < 0.6 using `yolo11m.pt` on an enlarged crop (thresholds calibrated by visual review, see constants in `detect.py`). Clips processed in v2 are listed in `done_v2.txt`; the viewer replaces only v1 lines of the classes named there (`<clip><TAB>person,bike<TAB>at<TAB>size`; for old entries without classes see `split_old`). `--redo-persons` re-runs done clips with persons in v2. The viewer marks tracks `weak` (failed verification, low/short confidence, unverified v1 two-wheelers) and hides them except in the "Fehlalarme" review filter.
- `detect.py --watch SEK` keeps processing newly downloaded clips. Pass folders, not globbed file lists (Windows command-line limit).
- Night: IR overexposes plates, so plate reads are mostly daylight/colour-mode only.
