#!/usr/bin/env python3
import json
import os
import subprocess
import tempfile
import threading
import uuid
from functools import wraps
from pathlib import Path

import msal
import requests
import yt_dlp
import imageio_ffmpeg
from flask import (Flask, Response, flash, jsonify, redirect, render_template,
                   request, session, stream_with_context, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

import config

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config["SESSION_COOKIE_SECURE"] = config.APP_BASE_URL.startswith("https://")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# In-memory job store (keyed by job_id; fine for single-instance Container App).
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


# ------------------------------------------------------------------ auth

def _msal_app():
    return msal.ConfidentialClientApplication(
        config.MS_CLIENT_ID, authority=config.MS_AUTHORITY,
        client_credential=config.MS_CLIENT_SECRET)


def current_user():
    user = session.get("user")
    if user and config.MS_CONFIGURED and not user.get("ms"):
        return None
    return user


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrapper


@app.context_processor
def inject():
    return {"user": current_user(), "ms_configured": config.MS_CONFIGURED,
            "portal_url": config.PORTAL_URL}


@app.route("/login")
def login():
    if not config.MS_CONFIGURED:
        return render_template("login.html", dev=True)
    flow = _msal_app().initiate_auth_code_flow(
        config.MS_SCOPES, redirect_uri=config.APP_BASE_URL + config.MS_REDIRECT_PATH)
    session["flow"] = flow
    session["next"] = request.args.get("next") or "/"
    return render_template("login.html", dev=False, auth_url=flow["auth_uri"])


@app.route("/dev-login", methods=["POST"])
def dev_login():
    if config.MS_CONFIGURED:
        return redirect(url_for("login"))
    email = request.form.get("email", "").strip().lower()
    if not email:
        flash("Enter an email address.")
        return redirect(url_for("login"))
    session["user"] = {"email": email, "name": request.form.get("name") or email}
    return redirect(url_for("index"))


@app.route(config.MS_REDIRECT_PATH)
def auth_callback():
    try:
        result = _msal_app().acquire_token_by_auth_code_flow(session.pop("flow", {}), request.args)
    except ValueError:
        flash("Sign-in expired, please try again.")
        return redirect(url_for("login"))
    if "error" in result:
        flash(f"Sign-in failed: {result.get('error_description', result['error'])}")
        return redirect(url_for("login"))
    claims = result.get("id_token_claims", {})
    email = (claims.get("preferred_username") or claims.get("email") or "").lower()
    session["user"] = {
        "email": email,
        "name": claims.get("name") or email,
        "ms": True,
        "access_token": result.get("access_token"),
    }
    return redirect(session.pop("next", "/"))


@app.route("/logout")
def logout():
    session.clear()
    if config.MS_CONFIGURED:
        return redirect(f"{config.MS_AUTHORITY}/oauth2/v2.0/logout?post_logout_redirect_uri={config.APP_BASE_URL}")
    return redirect(url_for("login"))


# ------------------------------------------------------------------ download helpers

def _make_ppt_mp4(src: str, dst: str, set_progress):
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
        "-movflags", "+faststart", "-brand", "mp42",
        dst,
    ]
    set_progress("Converting for PowerPoint compatibility…")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Conversion failed:\n{result.stderr[-2000:]}")
    if not os.path.exists(dst):
        raise RuntimeError("ffmpeg finished but output file not found.")


def _upload_to_onedrive(token: str, file_path: str, filename: str, set_progress) -> str:
    """Upload to the user's OneDrive and return the web URL."""
    set_progress("Uploading to OneDrive…")
    folder = config.ONEDRIVE_FOLDER
    headers = {"Authorization": f"Bearer {token}"}

    # Ensure target folder exists.
    mkdir_url = f"https://graph.microsoft.com/v1.0/me/drive/root:/{folder}:/children"
    r = requests.post(mkdir_url, headers=headers, json={
        "name": folder, "folder": {}, "@microsoft.graph.conflictBehavior": "rename"
    })
    # Ignore 409 conflict (folder already exists).

    # Upload via upload session for files of any size.
    session_url = f"https://graph.microsoft.com/v1.0/me/drive/root:/{folder}/{filename}:/createUploadSession"
    r = requests.post(session_url, headers=headers, json={
        "item": {"@microsoft.graph.conflictBehavior": "rename"}
    })
    r.raise_for_status()
    upload_url = r.json()["uploadUrl"]

    file_size = os.path.getsize(file_path)
    chunk_size = 10 * 1024 * 1024  # 10 MB
    uploaded = 0
    with open(file_path, "rb") as f:
        while uploaded < file_size:
            chunk = f.read(chunk_size)
            end = uploaded + len(chunk) - 1
            r = requests.put(upload_url, data=chunk, headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {uploaded}-{end}/{file_size}",
            })
            r.raise_for_status()
            uploaded += len(chunk)
            pct = int(uploaded / file_size * 100)
            set_progress(f"Uploading to OneDrive… {pct}%")

    item = r.json()
    return item.get("webUrl", "")


def _run_job(job_id: str, url: str, access_token: str):
    def set_progress(msg, done=False, error=None, web_url=None):
        with _jobs_lock:
            _jobs[job_id].update({"message": msg, "done": done, "error": error, "web_url": web_url})

    with tempfile.TemporaryDirectory(dir=config.WORK_DIR) as tmpdir:
        try:
            raw_path = os.path.join(tmpdir, "video.%(ext)s")
            ppt_path = os.path.join(tmpdir, "video_ppt.mp4")

            set_progress("Fetching video info…")
            ydl_opts = {
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                "merge_output_format": "mp4",
                "outtmpl": raw_path,
                "noplaylist": True,
                "overwrites": True,
                "nopart": True,
                "quiet": True,
                "progress_hooks": [lambda d: set_progress(
                    f"Downloading… {d.get('_percent_str', '').strip()}"
                    if d["status"] == "downloading" else "Download complete."
                )],
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get("title", "video")

            # Find the downloaded file.
            candidates = list(Path(tmpdir).glob("video.*"))
            candidates = [f for f in candidates if "_ppt" not in f.name]
            if not candidates:
                raise RuntimeError("Downloaded file not found in temp directory.")
            src = str(candidates[0])
            safe_title = "".join(c if c.isalnum() or c in " -_()" else "_" for c in title).strip()[:80]
            final_name = f"{safe_title}.mp4"

            _make_ppt_mp4(src, ppt_path, set_progress)
            os.remove(src)

            if access_token:
                web_url = _upload_to_onedrive(access_token, ppt_path, final_name, set_progress)
                set_progress(f'Done! "{final_name}" saved to your OneDrive → {config.ONEDRIVE_FOLDER}',
                             done=True, web_url=web_url)
            else:
                # Dev mode: no OneDrive, tell the user the file would have been uploaded.
                set_progress(f'Done! "{final_name}" ready. (Dev mode: OneDrive upload skipped)', done=True)

        except Exception as exc:
            set_progress(str(exc), done=True, error=str(exc))


# ------------------------------------------------------------------ routes

@app.route("/")
@login_required
def index():
    return render_template("index.html", onedrive_folder=config.ONEDRIVE_FOLDER)


@app.route("/api/token")
@login_required
def api_token():
    """Returns the current user's OneDrive access token to the local agent."""
    token = current_user().get("access_token")
    if not token:
        return jsonify(error="No token available. Please sign out and sign in again."), 401
    return jsonify(access_token=token)


@app.route("/agent/download")
@login_required
def agent_download():
    return render_template("agent_download.html")


@app.route("/download", methods=["POST"])
@login_required
def download():
    url = (request.form.get("url") or "").strip()
    if not url:
        return jsonify(error="Please enter a YouTube URL."), 400

    job_id = str(uuid.uuid4())
    access_token = current_user().get("access_token") if config.MS_CONFIGURED else None

    with _jobs_lock:
        _jobs[job_id] = {"message": "Starting…", "done": False, "error": None, "web_url": None}

    threading.Thread(target=_run_job, args=(job_id, url, access_token), daemon=True).start()
    return jsonify(job_id=job_id)


@app.route("/progress/<job_id>")
@login_required
def progress(job_id: str):
    def generate():
        import time
        while True:
            with _jobs_lock:
                job = _jobs.get(job_id, {}).copy()
            yield f"data: {json.dumps(job)}\n\n"
            if job.get("done"):
                # Clean up after a brief delay so the client can read the final message.
                def cleanup():
                    time.sleep(30)
                    with _jobs_lock:
                        _jobs.pop(job_id, None)
                threading.Thread(target=cleanup, daemon=True).start()
                break
            time.sleep(0.8)

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=config.PORT, debug=False)
