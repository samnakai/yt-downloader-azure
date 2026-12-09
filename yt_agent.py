#!/usr/bin/env python3
"""
Hopehill Video Agent — runs silently in the background on the user's machine.
Listens on localhost:45679, accepts download requests from videos.apptools.hopehill.ca.
Uses local browser cookies so YouTube never sees a bot.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

import imageio_ffmpeg
import requests
import yt_dlp
from flask import Flask, Response, jsonify, request, stream_with_context

VERSION = "1.0.0"
PORT = 45679
ALLOWED_ORIGINS = {
    "https://videos.apptools.hopehill.ca",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}
ONEDRIVE_FOLDER = "Hopehill Videos"
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
# yt-dlp looks for a binary named "ffmpeg" — create a symlink if the bundled one has a different name
_FFMPEG_DIR = os.path.join(os.path.expanduser("~"), ".yt-agent-bin")
os.makedirs(_FFMPEG_DIR, exist_ok=True)
_FFMPEG_LINK = os.path.join(_FFMPEG_DIR, "ffmpeg")
if not os.path.exists(_FFMPEG_LINK):
    os.symlink(FFMPEG_PATH, _FFMPEG_LINK)

app = Flask(__name__)
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


# ------------------------------------------------------------------ CORS

def _cors(response):
    origin = request.headers.get("Origin", "")
    if origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.after_request
def after(response):
    return _cors(response)


@app.route("/ping")
def ping():
    return jsonify(ok=True, version=VERSION)


@app.route("/download", methods=["POST", "OPTIONS"])
def download():
    if request.method == "OPTIONS":
        return jsonify(ok=True)
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    token = data.get("access_token", "")
    if not url:
        return jsonify(error="No URL provided."), 400
    job_id = str(uuid.uuid4())
    with _lock:
        _jobs[job_id] = {"message": "Starting…", "done": False, "error": None, "web_url": None}
    threading.Thread(target=_run_job, args=(job_id, url, token), daemon=True).start()
    return jsonify(job_id=job_id)


@app.route("/progress/<job_id>")
def progress(job_id):
    def generate():
        import time
        while True:
            with _lock:
                job = _jobs.get(job_id, {}).copy()
            yield f"data: {json.dumps(job)}\n\n"
            if job.get("done"):
                def _cleanup():
                    time.sleep(30)
                    with _lock:
                        _jobs.pop(job_id, None)
                threading.Thread(target=_cleanup, daemon=True).start()
                break
            time.sleep(0.8)
    r = Response(stream_with_context(generate()), mimetype="text/event-stream",
                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return _cors(r)


# ------------------------------------------------------------------ download

def _find_cookies():
    browsers = (["chrome", "edge", "firefox"] if sys.platform == "win32"
                else ["chrome", "safari", "firefox"])  # Chrome first — Safari keychain can stall
    for browser in browsers:
        try:
            with yt_dlp.YoutubeDL({"cookiesfrombrowser": (browser,), "quiet": True}) as ydl:
                ydl.cookiejar
            return (browser,)
        except Exception:
            continue
    return None


def _convert(src, dst, set_progress):
    scale = (
        "scale='if(gt(iw,1920),1920,trunc(iw/2)*2)'"
        ":'if(gt(ih,1080),1080,trunc(ih/2)*2)'"
        ":force_original_aspect_ratio=decrease"
        ",pad=ceil(iw/2)*2:ceil(ih/2)*2"
    )
    cmd = [
        FFMPEG_PATH, "-y", "-i", src,
        "-vf", scale,
        "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.1",
        "-pix_fmt", "yuv420p", "-preset", "medium", "-crf", "26",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart", "-brand", "mp42", dst,
    ]
    set_progress("Converting for PowerPoint compatibility…")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Conversion failed:\n{result.stderr[-2000:]}")


def _upload(token, file_path, filename, set_progress):
    set_progress("Uploading to OneDrive…")
    headers = {"Authorization": f"Bearer {token}"}
    r = requests.post(
        f"https://graph.microsoft.com/v1.0/me/drive/root:/{ONEDRIVE_FOLDER}/{filename}:/createUploadSession",
        headers=headers, json={"item": {"@microsoft.graph.conflictBehavior": "rename"}})
    r.raise_for_status()
    upload_url = r.json()["uploadUrl"]
    file_size = os.path.getsize(file_path)
    chunk = 10 * 1024 * 1024
    uploaded = 0
    with open(file_path, "rb") as f:
        while uploaded < file_size:
            data = f.read(chunk)
            end = uploaded + len(data) - 1
            r = requests.put(upload_url, data=data, headers={
                "Content-Length": str(len(data)),
                "Content-Range": f"bytes {uploaded}-{end}/{file_size}",
            })
            r.raise_for_status()
            uploaded += len(data)
            set_progress(f"Uploading to OneDrive… {int(uploaded/file_size*100)}%")
    return r.json().get("webUrl", "")


def _run_job(job_id, url, access_token):
    def sp(msg, done=False, error=None, web_url=None):
        with _lock:
            _jobs[job_id].update({"message": msg, "done": done, "error": error, "web_url": web_url})
    with tempfile.TemporaryDirectory() as tmp:
        try:
            sp("Fetching video info…")
            opts = {
                "format": "bestvideo+bestaudio/best",
                "merge_output_format": "mp4",
                "ffmpeg_location": _FFMPEG_DIR,
                "outtmpl": os.path.join(tmp, "video.%(ext)s"),
                "noplaylist": True, "overwrites": True, "nopart": True, "quiet": True,
                "no_color": True,
                "progress_hooks": [lambda d: sp(
                    f"Downloading… {d.get('_percent_str','').strip()}"
                    if d["status"] == "downloading" else "Download complete.")],
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get("title", "video")
            candidates = [f for f in Path(tmp).glob("video.*") if "_ppt" not in f.name]
            if not candidates:
                raise RuntimeError("Downloaded file not found.")
            safe = "".join(c if c.isalnum() or c in " -_()" else "_" for c in title).strip()[:80]
            final = f"{safe}.mp4"
            ppt = os.path.join(tmp, "video_ppt.mp4")
            _convert(str(candidates[0]), ppt, sp)
            if access_token:
                web_url = _upload(access_token, ppt, final, sp)
                sp(f'Done! "{final}" saved to OneDrive → {ONEDRIVE_FOLDER}', done=True, web_url=web_url)
            else:
                sp(f'Done! "{final}" ready.', done=True)
        except Exception as exc:
            sp(str(exc), done=True, error=str(exc))


# ------------------------------------------------------------------ autostart

def _install_mac():
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    path = plist_dir / "ca.hopehill.yt-agent.plist"
    exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
    path.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>ca.hopehill.yt-agent</string>
  <key>ProgramArguments</key><array><string>{exe}</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{Path.home()}/Library/Logs/yt-agent.log</string>
  <key>StandardErrorPath</key><string>{Path.home()}/Library/Logs/yt-agent.log</string>
</dict></plist>""")
    os.system(f"launchctl load '{path}'")


def _install_windows():
    import winreg
    exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
    k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                       r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
    winreg.SetValueEx(k, "HopehillYTAgent", 0, winreg.REG_SZ, exe)
    winreg.CloseKey(k)


if __name__ == "__main__":
    import socket
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            sys.exit(0)  # already running

    flag = Path.home() / ".yt-agent-installed"
    if not flag.exists():
        try:
            if sys.platform == "darwin":
                _install_mac()
            elif sys.platform == "win32":
                _install_windows()
            flag.touch()
        except Exception:
            pass

    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)
