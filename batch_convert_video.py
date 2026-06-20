"""
HandBrake Transcode Agent - batch_convert_video.py
===================================================
Runs on any Windows machine with HandBrakeCLI installed.
Reads the file queue from the dashboard API, transcodes each file,
and reports live progress back to the dashboard.

Usage:
    python batch_convert_video.py --dashboard http://192.168.86.70:5000

Options:
    --dashboard   URL of the dashboard (default: http://192.168.86.70:5000)
    --poll        Seconds between queue polls when idle (default: 30)
"""

import contextlib
import hashlib
import os
import sys
import re
import time
import socket
import argparse
import logging
import subprocess
import urllib.request
import urllib.error
import json
import datetime
import shutil
import threading

# Global state for active HandBrake process (used for forceful stop)
current_handbrake_proc = None
stop_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_DASHBOARD = "http://192.168.86.70:5000"
REPORT_INTERVAL   = 5      # seconds between progress reports during encode
IDLE_POLL         = 30     # seconds to wait when queue is empty
PAUSE_POLL        = 10     # seconds to wait when paused

HOSTNAME = socket.gethostname()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("agent")

# ---------------------------------------------------------------------------
# File hashing (mirrors the server-side implementation)
# ---------------------------------------------------------------------------

_HASH_CHUNK = 4 * 1024 * 1024  # 4 MB from each end


def compute_file_hash(filepath: str) -> str:
    """
    Fast partial hash: SHA-256 of (file_size || first 4 MB || last 4 MB).
    Keeps runtime well under a second even for large files on a network drive.
    Returns a hex string, or '' if the file is unreadable.
    """
    try:
        size = os.path.getsize(filepath)
        h = hashlib.sha256()
        h.update(size.to_bytes(8, "little"))
        with open(filepath, "rb") as f:
            h.update(f.read(_HASH_CHUNK))
            if size > _HASH_CHUNK:
                f.seek(max(0, size - _HASH_CHUNK))
                h.update(f.read(_HASH_CHUNK))
        return h.hexdigest()
    except Exception as e:
        log.warning("Could not hash %s: %s", filepath, e)
        return ""

# ---------------------------------------------------------------------------
# Dashboard API helpers
# ---------------------------------------------------------------------------

def _api(dashboard_url: str, path: str, method: str = "GET", payload: dict = None, timeout: int = 15):
    """Simple HTTP helper using only stdlib."""
    url = dashboard_url.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload else None
    headers = {"Content-Type": "application/json", "User-Agent": f"TranscodeAgent/{HOSTNAME}"}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        log.warning("HTTP %s %s -> %s", method, url, e.code)
        return {}
    except Exception as e:
        log.warning("API error %s %s: %s", method, url, e)
        return {}


def report_status(dashboard_url: str, status: str, current_file: str = "",
                  progress: float = 0.0, request_file: bool = False, extra: dict = None) -> dict:
    """POST status update to dashboard. Returns the response dict."""
    payload = {
        "hostname": HOSTNAME,
        "status": status,
        "current_file": current_file,
        "progress": round(progress, 1),
        "request_file": request_file,
    }
    if extra:
        payload.update(extra)
    # File-request calls may wait for a slow filesystem scan on the server; give them more room.
    timeout = 45 if request_file else 15
    return _api(dashboard_url, "/api/report", method="POST", payload=payload, timeout=timeout)


def _should_stop_current_work(dashboard_url: str) -> bool:
    """Check with the dashboard if this agent has been told to stop."""
    try:
        resp = _api(dashboard_url, f"/api/agents/{HOSTNAME}")
        return bool(resp.get("paused", False))
    except Exception:
        return False


def kill_current_handbrake():
    """Forcefully terminate the running HandBrakeCLI process if any."""
    global current_handbrake_proc
    with stop_lock:
        if current_handbrake_proc and current_handbrake_proc.poll() is None:
            try:
                current_handbrake_proc.kill()
                log.warning("Killed running HandBrakeCLI process due to stop request.")
            except Exception as e:
                log.error("Failed to kill HandBrake process: %s", e)
        current_handbrake_proc = None


def post_log(dashboard_url: str, level: str, message: str):
    """POST a log entry to the dashboard."""
    _api(dashboard_url, "/api/logs", method="POST", payload={
        "hostname": HOSTNAME,
        "level": level,
        "message": message,
    })


def record_processed(dashboard_url: str, filepath: str, result: str, note: str = "", file_hash: str = ""):
    """POST a processed-file record to the dashboard."""
    _api(dashboard_url, "/api/processed", method="POST", payload={
        "hostname": HOSTNAME,
        "filepath": filepath,
        "result": result,   # success | failure | no-change
        "note": note,
        "file_hash": file_hash,
    })


def get_settings(dashboard_url: str) -> dict:
    """Fetch global settings from the dashboard."""
    return _api(dashboard_url, "/api/settings")

# ---------------------------------------------------------------------------
# FFprobe exclusion check
# ---------------------------------------------------------------------------

def find_ffprobe(configured_path: str = "") -> str | None:
    """
    Locate ffprobe. Checks (in order):
      1. The path configured in dashboard settings
      2. PATH
      3. Common Windows install locations
    """
    if configured_path and os.path.isfile(configured_path):
        return configured_path

    found = shutil.which("ffprobe") or shutil.which("ffprobe.exe")
    if found:
        return found

    candidates = [
        r"C:\ffmpeg\bin\ffprobe.exe",
        r"C:\Program Files\ffmpeg\bin\ffprobe.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffprobe.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def probe_file(filepath: str, ffprobe_path: str) -> dict | None:
    """
    Run ffprobe on filepath and return a dict with keys:
        container   - format name (e.g. 'mov,mp4,m4a,3gp,3g2,mj2')
        video_codec - codec_name of first video stream (e.g. 'h264')
        audio_codec - codec_name of first audio stream (e.g. 'aac')
    Returns None if ffprobe fails.
    """
    cmd = [
        ffprobe_path,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        filepath,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode != 0:
            log.warning("ffprobe returned %d for %s", result.returncode, filepath)
            return None
        info = json.loads(result.stdout)
    except Exception as e:
        log.warning("ffprobe error for %s: %s", filepath, e)
        return None

    fmt = info.get("format", {})
    container = fmt.get("format_name", "")

    video_codec = ""
    audio_codec = ""
    for stream in info.get("streams", []):
        codec_type = stream.get("codec_type", "")
        codec_name = stream.get("codec_name", "")
        if codec_type == "video" and not video_codec:
            video_codec = codec_name
        elif codec_type == "audio" and not audio_codec:
            audio_codec = codec_name

    return {"container": container, "video_codec": video_codec, "audio_codec": audio_codec}


def matches_exclusion(probe: dict, container: str, audio_codec: str, video_codec: str) -> bool:
    """
    Return True if the probed file already matches ALL exclusion criteria.
    Comparison is case-insensitive. The container check looks for the
    desired format anywhere in the comma-separated format_name string.
    """
    probe_container = probe.get("container", "").lower()
    want_container  = container.strip().lower()
    container_ok = (want_container in probe_container.split(",")) if want_container else True

    probe_video = probe.get("video_codec", "").lower()
    want_video  = video_codec.strip().lower()
    video_ok = (probe_video == want_video) if want_video else True

    probe_audio = probe.get("audio_codec", "").lower()
    want_audio  = audio_codec.strip().lower()
    audio_ok = (probe_audio == want_audio) if want_audio else True

    return container_ok and video_ok and audio_ok


def check_exclusion(filepath: str, settings: dict, dashboard_url: str) -> bool:
    """
    Returns True if the file should be SKIPPED (already matches exclusion criteria).
    Logs and records the result appropriately.
    """
    if settings.get("exclusion_enabled", "false") != "true":
        return False

    exc_container = settings.get("exclusion_container", "mp4")
    exc_audio     = settings.get("exclusion_audio_codec", "aac")
    exc_video     = settings.get("exclusion_video_codec", "h264")
    ffprobe_cfg   = settings.get("ffprobe_path", "")

    ffprobe = find_ffprobe(ffprobe_cfg)
    if not ffprobe:
        log.warning("ffprobe not found — exclusion check skipped for %s", os.path.basename(filepath))
        post_log(dashboard_url, "WARN",
                 f"ffprobe not found; exclusion check skipped for {os.path.basename(filepath)}")
        return False

    log.info("Checking exclusion criteria for: %s", os.path.basename(filepath))
    probe = probe_file(filepath, ffprobe)
    if probe is None:
        log.warning("Could not probe %s — will transcode anyway", os.path.basename(filepath))
        return False

    log.info("  Probe -> container=%s  video=%s  audio=%s",
             probe["container"], probe["video_codec"], probe["audio_codec"])

    if matches_exclusion(probe, exc_container, exc_audio, exc_video):
        note = (
            f"Already {exc_container.upper()} / video:{probe['video_codec']} / audio:{probe['audio_codec']} "
            f"— matches exclusion criteria, no transcode needed"
        )
        log.info("No change needed: %s", os.path.basename(filepath))
        post_log(dashboard_url, "INFO", f"No change: {os.path.basename(filepath)} — {note}")
        record_processed(dashboard_url, filepath, "no-change", note)
        return True

    return False

# ---------------------------------------------------------------------------
# HandBrake encode
# ---------------------------------------------------------------------------

PROGRESS_RE  = re.compile(r"Encoding:.*?(\d+\.\d+)\s*%", re.IGNORECASE)
PROGRESS_RE2 = re.compile(r"(\d+\.\d+)\s*%")


@contextlib.contextmanager
def _finalizing_heartbeat(dashboard_url: str, current_file: str, interval: int = 30):
    """Send periodic 'running' heartbeats during slow file-move operations so the
    dashboard staleness check (90 s) does not flip the agent to 'stopped'."""
    stop_evt = threading.Event()

    def _beat():
        while not stop_evt.wait(interval):
            report_status(dashboard_url, "running", current_file, 100.0)

    t = threading.Thread(target=_beat, daemon=True, name="finalizing-heartbeat")
    t.start()
    try:
        yield
    finally:
        stop_evt.set()
        t.join(timeout=5)


def parse_progress(line: str) -> float | None:
    m = PROGRESS_RE.search(line)
    if m:
        return float(m.group(1))
    m = PROGRESS_RE2.search(line)
    if m:
        return float(m.group(1))
    return None


def build_output_path(input_path: str, output_ext: str, temp_folder: str = "") -> str:
    """
    Returns the path where HandBrake should write the transcoded file.
    If temp_folder is provided, it writes inside the temp folder while
    preserving the relative directory structure from the source.
    """
    if not temp_folder:
        base, _ = os.path.splitext(input_path)
        return base + "_transcoded." + output_ext.lstrip(".")

    # Use temp folder + relative path
    try:
        # Try to make a relative path for folder mirroring
        rel_dir = os.path.dirname(os.path.relpath(input_path, start=os.path.splitdrive(input_path)[0] + "\\"))
    except Exception:
        rel_dir = ""

    base_name = os.path.splitext(os.path.basename(input_path))[0]
    output_dir = os.path.join(temp_folder, rel_dir) if rel_dir else temp_folder

    # Ensure the directory exists
    os.makedirs(output_dir, exist_ok=True)

    return os.path.join(output_dir, base_name + "_transcoded." + output_ext.lstrip("."))


def build_handbrake_cmd(
    handbrake_cli: str,
    input_path: str,
    output_path: str,
    preset_mode: str,
    preset: str,
    preset_import_file: str,
) -> list[str]:
    
    """Build the HandBrakeCLI command list based on preset mode."""
    cmd = [handbrake_cli, "-i", input_path, "-o", output_path, "--optimize"]

    if preset_mode == "import":
        cmd += ["--preset-import-file", preset_import_file]
        if preset:   # Required even with import file - selects which preset inside the file
            cmd += ["--preset", preset]
    else:
        if preset:
            cmd += ["--preset", preset]

    return cmd


def transcode_file(
    input_path: str,
    handbrake_cli: str,
    preset_mode: str,
    preset: str,
    preset_import_file: str,
    output_ext: str,
    done_ext: str,
    dashboard_url: str,
    progress_callback,
    temp_transcode_folder: str = "",
) -> bool:
    """Run HandBrakeCLI on input_path. Returns True on success."""
    output_path = build_output_path(input_path, output_ext, temp_transcode_folder)
    
    # Get the final path (original filename without _transcoded suffix)
    base, ext = os.path.splitext(input_path)
    final_path = base + "." + output_ext.lstrip(".")

    cmd = build_handbrake_cmd(handbrake_cli, input_path, output_path,
                              preset_mode, preset, preset_import_file)

    log.info("Starting encode: %s", input_path)
    log.info("Output:          %s", output_path)
    log.info("Command: %s", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    post_log(dashboard_url, "INFO", f"Starting encode: {os.path.basename(input_path)}")

    global current_handbrake_proc

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        with stop_lock:
            current_handbrake_proc = proc

        # Check immediately if we were told to stop before we even started producing output
        if _should_stop_current_work(dashboard_url):
            kill_current_handbrake()
            post_log(dashboard_url, "WARN", f"Agent stopped while starting encode of {os.path.basename(input_path)}")
            return False

    except FileNotFoundError:
        msg = f"HandBrakeCLI not found at: {handbrake_cli}"
        log.error(msg)
        post_log(dashboard_url, "ERROR", msg)
        return False
    except Exception as e:
        msg = f"Failed to start HandBrakeCLI: {e}"
        log.error(msg)
        post_log(dashboard_url, "ERROR", msg)
        return False

    last_report = time.time()
    current_progress = 0.0
    last_stop_check = time.time()

    for line in proc.stdout:
        line = line.rstrip()
        if line:
            pct = parse_progress(line)
            if pct is not None:
                current_progress = pct
            elif not line.startswith("\r"):
                log.debug("HB: %s", line)

        now = time.time()
        if now - last_report >= REPORT_INTERVAL:
            progress_callback(current_progress)
            last_report = now

        # Periodically check if the agent was told to stop while running HandBrake
        if now - last_stop_check >= 2.0:  # check every 2 seconds
            last_stop_check = now
            if _should_stop_current_work(dashboard_url):
                kill_current_handbrake()
                post_log(dashboard_url, "WARN", f"Agent stopped during encode of {os.path.basename(input_path)}")
                return False

    proc.wait()
    with stop_lock:
        current_handbrake_proc = None
    progress_callback(100.0 if proc.returncode == 0 else current_progress)

    if proc.returncode == 0:
        # Report that we're entering the final file move / copy phase.
        # This prevents the dashboard from marking the agent as "stopped" due to staleness
        # while performing potentially slow file operations on large videos.
        progress_callback(100.0)
        report_status(dashboard_url, "running", input_path, 100.0)

        # Safely replace the original file:
        # 1. Move transcoded file into the target directory under a temp name first.
        # 2. Only delete the original AFTER the good file is safely in the target directory.
        # 3. Then rename to final name.
        try:
            final_dir = os.path.dirname(final_path) or "."
            os.makedirs(final_dir, exist_ok=True)

            # Temporary name in the *original* directory (safer for cross-drive moves + atomic final rename)
            temp_final_name = os.path.join(final_dir, os.path.basename(final_path) + ".transcoding")

            log.info("Moving transcoded file from temp location into target dir: %s -> %s", output_path, temp_final_name)
            # Large files on network drives can take many minutes to copy.
            # The heartbeat thread keeps the dashboard from marking us as stale (stopped).
            with _finalizing_heartbeat(dashboard_url, input_path):
                shutil.move(output_path, temp_final_name)

            # At this point a valid transcoded file exists in the target directory.
            # It is now safe to delete the original.
            if os.path.exists(input_path):
                log.info("Deleting original file: %s", input_path)
                os.remove(input_path)

            # Final atomic rename (on same drive)
            log.info("Renaming %s -> %s", temp_final_name, final_path)
            os.rename(temp_final_name, final_path)

            log.info("Encode complete: %s", os.path.basename(final_path))
            post_log(dashboard_url, "INFO", f"Encode complete: {os.path.basename(final_path)}")

            # Record the final output path as processed in the database.
            # This is important for in-place replacement workflows where the
            # transcoded file ends up at a path that is still monitored by
            # source_folders. Using the database (not .done files) as requested.
            try:
                record_processed(dashboard_url, final_path, "success", "transcoded output")
            except Exception:
                pass

            # One more status update after successful finalization
            report_status(dashboard_url, "running", input_path, 100.0)

        except Exception as e:
            msg = f"Error during final file move: {e}"
            log.error(msg)
            post_log(dashboard_url, "ERROR", msg)

            # Cleanup any leftover temp files
            if 'temp_final_name' in locals() and os.path.exists(temp_final_name):
                try:
                    os.remove(temp_final_name)
                except Exception:
                    pass
            if os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except Exception:
                    pass
            return False
        
        return True
    else:
        msg = f"HandBrakeCLI exited with code {proc.returncode} for: {os.path.basename(input_path)}"
        log.error(msg)
        post_log(dashboard_url, "ERROR", msg)
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
                log.info("Removed partial output: %s", output_path)
            except Exception:
                pass
        return False


def worker_loop(dashboard_url: str, work_type: str, idle_poll: int):
    """
    Worker loop for either 'cpu' or 'gpu' work.
    Runs independently in its own thread.
    """
    log.info(f"[{work_type.upper()}] Worker started")

    while True:
        try:
            # Request a file of the specific work type
            resp = report_status(
                dashboard_url,
                "idle",
                request_file=True,
                extra={"work_type": work_type}
            )

            if not resp:
                time.sleep(idle_poll)
                continue

            # Check if this worker type is enabled for this agent
            if work_type == "cpu" and not resp.get("cpu_enabled", True):
                time.sleep(idle_poll)
                continue
            if work_type == "gpu" and not resp.get("gpu_enabled", True):
                time.sleep(idle_poll)
                continue

            if resp.get("paused", False):
                time.sleep(5)
                continue

            next_file = resp.get("next_file")
            if not next_file:
                time.sleep(idle_poll)
                continue

            # Hash the source file now, before encoding starts and before the
            # original is deleted on success.  Stored against the processed record
            # so renamed copies of the same file are skipped in future scans.
            src_hash = compute_file_hash(next_file)
            if src_hash:
                log.info("[%s] Source hash: %s", work_type.upper(), src_hash[:16] + "…")

            # Determine which preset to use based on work type
            if work_type == "cpu":
                preset_mode = resp.get("cpu_preset_mode", "preset")
                preset = resp.get("cpu_preset", "H.265 MKV 1080p30")
                preset_import_file = resp.get("cpu_preset_import_file", "")
            else:
                preset_mode = resp.get("gpu_preset_mode", "preset")
                preset = resp.get("gpu_preset", "H.265 MKV 1080p30")
                preset_import_file = resp.get("gpu_preset_import_file", "")

            handbrake_cli = resp.get("handbrake_cli", "HandBrakeCLI.exe")
            output_ext = resp.get("output_extension", "mkv")
            done_ext = resp.get("done_marker_ext", ".done")
            temp_transcode_folder = resp.get("temp_transcode_folder") or None

            # Validate HandBrakeCLI
            if not os.path.isfile(handbrake_cli):
                found = shutil.which("HandBrakeCLI") or shutil.which("HandBrakeCLI.exe")
                if found:
                    handbrake_cli = found
                else:
                    log.error(f"[{work_type.upper()}] HandBrakeCLI not found")
                    time.sleep(30)
                    continue

            # Run the transcode
            def progress_callback(pct):
                report_status(dashboard_url, "running", next_file, pct, extra={"work_type": work_type})

            success = transcode_file(
                input_path=next_file,
                handbrake_cli=handbrake_cli,
                preset_mode=preset_mode,
                preset=preset,
                preset_import_file=preset_import_file,
                output_ext=output_ext,
                done_ext=done_ext,
                dashboard_url=dashboard_url,
                progress_callback=progress_callback,
                temp_transcode_folder=temp_transcode_folder,
            )

            if success:
                record_processed(dashboard_url, next_file, "success", f"{work_type.upper()} encode", file_hash=src_hash)
                log.info(f"[{work_type.upper()}] Successfully processed: {os.path.basename(next_file)}")
            else:
                record_processed(dashboard_url, next_file, "failure", f"{work_type.upper()} encode failed", file_hash=src_hash)

        except Exception as e:
            log.exception(f"[{work_type.upper()}] Worker error: {e}")
            time.sleep(5)


# ---------------------------------------------------------------------------
# Main agent entry point (launches CPU and/or GPU workers)
# ---------------------------------------------------------------------------

def run_agent(dashboard_url: str, idle_poll: int = IDLE_POLL):
    log.info("=" * 60)
    log.info("  HandBrake Transcode Agent (Dual CPU/GPU mode)")
    log.info("  Hostname:  %s", HOSTNAME)
    log.info("  Dashboard: %s", dashboard_url)
    log.info("=" * 60)

    post_log(dashboard_url, "INFO", "Agent started (Dual CPU/GPU mode)")

    # Launch two independent worker threads.
    # Each worker will only run jobs for its capability type.
    threading.Thread(
        target=worker_loop,
        args=(dashboard_url, "cpu", idle_poll),
        daemon=True,
        name="CPU-Worker"
    ).start()

    threading.Thread(
        target=worker_loop,
        args=(dashboard_url, "gpu", idle_poll),
        daemon=True,
        name="GPU-Worker"
    ).start()

    # Keep the main thread alive
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        log.info("Agent shutting down...")
        kill_current_handbrake()
        sys.exit(0)

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="HandBrake Transcode Agent",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--dashboard",
        default=DEFAULT_DASHBOARD,
        help="URL of the transcode dashboard",
    )
    parser.add_argument(
        "--poll",
        type=int,
        default=IDLE_POLL,
        help="Seconds to wait between queue polls when idle",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        run_agent(
            dashboard_url=args.dashboard,
            idle_poll=args.poll,
        )
    except KeyboardInterrupt:
        log.info("Agent stopped by user.")
        sys.exit(0)


if __name__ == "__main__":
    main()
