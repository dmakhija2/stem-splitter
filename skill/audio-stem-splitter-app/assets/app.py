"""
Splitter Web — a thin web front-end for an existing local Demucs splitter.

What it does:
  1. Lets people sign in with Google or Facebook (OAuth).
  2. Lets a signed-in user request a track (a URL + a name).
  3. Runs your existing `split_audio.py` on this machine, indexes the
     resulting stems per-user in a local SQLite DB, and lets the owner
     download them.

It is designed to be published through your already-working Cloudflare
Tunnel, so it never needs to be the public entry point itself — the tunnel
points at http://127.0.0.1:8000 (or whatever PORT you set).

Heavy audio work is done by your *existing* script via subprocess; this app
only orchestrates. Jobs run one-at-a-time on a single background worker
thread, which is the right amount of concurrency for one machine.
"""

import os
import re
import time
import uuid
import queue
import shutil
import sqlite3
import mimetypes
import threading
import subprocess
import collections
from pathlib import Path
from datetime import datetime, timezone

from flask import (
    Flask, request, session, redirect,
    jsonify, render_template, send_file, abort,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv

load_dotenv()

# --------------------------------------------------------------------------
# Configuration (all via environment / .env — see .env.example)
# --------------------------------------------------------------------------
HOME = Path.home()

SECRET_KEY       = os.environ.get("SECRET_KEY", "")
PUBLIC_BASE_URL  = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
PORT             = int(os.environ.get("PORT", "8000"))

GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
FB_CLIENT_ID         = os.environ.get("FACEBOOK_CLIENT_ID", "")
FB_CLIENT_SECRET     = os.environ.get("FACEBOOK_CLIENT_SECRET", "")
FB_API_VERSION       = os.environ.get("FACEBOOK_API_VERSION", "v20.0")

# Where your existing splitter lives and how to invoke it.
SPLITTER_DIR    = Path(os.environ.get("SPLITTER_DIR") or str(HOME / "Splitter"))
SPLITTER_PYTHON = os.environ.get("SPLITTER_PYTHON", "python3.12")
SPLITTER_SCRIPT = os.environ.get("SPLITTER_SCRIPT", "split_audio.py")
DEMUCS_MODEL    = os.environ.get("DEMUCS_MODEL", "model_bs_roformer_ep_317_sdr_12.9755.ckpt")

# Demucs writes stems into this (flattened) directory; we diff it to find
# what a given job produced.
SEPARATED_DIR   = Path(os.environ.get("SEPARATED_DIR") or str(SPLITTER_DIR / "separated"))
# We copy each job's stems here, under a per-track folder we control, so
# downloads don't depend on your script's internal naming.
STEMS_DIR       = Path(os.environ.get("STEMS_DIR") or str(SPLITTER_DIR / "web_stems"))
DB_PATH         = Path(os.environ.get("DB_PATH") or str(SPLITTER_DIR / "splitter_web.db"))

JOB_TIMEOUT_SEC = int(os.environ.get("JOB_TIMEOUT_SEC", "1800"))  # 30 min

# Optional comma-separated allow-list of emails. If set, only these can use it.
ALLOWED_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("ALLOWED_EMAILS", "").split(",")
    if e.strip()
}

# Comma-separated emails that get the admin view (see everyone's tracks).
ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("ADMIN_EMAILS", "").split(",")
    if e.strip()
}

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".opus"}

if not SECRET_KEY:
    raise SystemExit('SECRET_KEY is required. Generate one: '
                     'python -c "import secrets; print(secrets.token_hex(32))"')
if not PUBLIC_BASE_URL:
    raise SystemExit("PUBLIC_BASE_URL is required (your tunnel URL, e.g. https://splitter.example.com)")

# --------------------------------------------------------------------------
# App + auth setup
# --------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = SECRET_KEY
# Behind the Cloudflare Tunnel we sit behind a proxy; trust forwarded headers.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_SECURE=True,      # tunnel terminates HTTPS
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",   # required so the OAuth callback keeps the cookie
)

oauth = OAuth(app)

if GOOGLE_CLIENT_ID:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

if FB_CLIENT_ID:
    oauth.register(
        name="facebook",
        client_id=FB_CLIENT_ID,
        client_secret=FB_CLIENT_SECRET,
        access_token_url=f"https://graph.facebook.com/{FB_API_VERSION}/oauth/access_token",
        authorize_url=f"https://www.facebook.com/{FB_API_VERSION}/dialog/oauth",
        api_base_url=f"https://graph.facebook.com/{FB_API_VERSION}/",
        client_kwargs={"scope": "email public_profile"},
    )

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
_db_lock = threading.Lock()

def db():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn

def init_db():
    SPLITTER_DIR.mkdir(parents=True, exist_ok=True)
    STEMS_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                provider         TEXT NOT NULL,
                provider_user_id TEXT NOT NULL,
                email            TEXT,
                name             TEXT,
                created_at       TEXT NOT NULL,
                UNIQUE(provider, provider_user_id)
            );
            CREATE TABLE IF NOT EXISTS tracks (
                id           TEXT PRIMARY KEY,
                user_id      INTEGER NOT NULL REFERENCES users(id),
                source_url   TEXT NOT NULL,
                display_name TEXT NOT NULL,
                slug         TEXT NOT NULL,
                status       TEXT NOT NULL,      -- queued | processing | done | error
                error        TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stems (
                id         TEXT PRIMARY KEY,
                track_id   TEXT NOT NULL REFERENCES tracks(id),
                kind       TEXT NOT NULL,        -- Vocals | Instrumental | Drums | ...
                filename   TEXT NOT NULL,
                path       TEXT NOT NULL,
                size       INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tracks_user ON tracks(user_id);
            CREATE INDEX IF NOT EXISTS idx_stems_track ON stems(track_id);
            """
        )

def now_iso():
    return datetime.now(timezone.utc).isoformat()

# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return dict(row) if row else None

def login_required_json():
    user = current_user()
    if not user:
        abort(401)
    return user

def is_admin(user):
    return bool(user) and bool(user.get("email")) and user["email"].lower() in ADMIN_EMAILS

def upsert_user(provider, provider_user_id, email, name):
    if ALLOWED_EMAILS and (not email or email.lower() not in ALLOWED_EMAILS):
        abort(403, "This account is not on the allow-list.")
    with _db_lock, db() as conn:
        conn.execute(
            """INSERT INTO users (provider, provider_user_id, email, name, created_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(provider, provider_user_id)
               DO UPDATE SET email=excluded.email, name=excluded.name""",
            (provider, provider_user_id, email, name, now_iso()),
        )
        row = conn.execute(
            "SELECT id FROM users WHERE provider=? AND provider_user_id=?",
            (provider, provider_user_id),
        ).fetchone()
    return row["id"]

# --------------------------------------------------------------------------
# Routes: pages + auth
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/login/<provider>")
def login(provider):
    if provider not in ("google", "facebook"):
        abort(404)
    client = oauth.create_client(provider)
    if client is None:
        abort(404, f"{provider} login is not configured on this server.")
    redirect_uri = f"{PUBLIC_BASE_URL}/auth/{provider}/callback"
    return client.authorize_redirect(redirect_uri)

@app.route("/auth/google/callback")
def auth_google_callback():
    token = oauth.google.authorize_access_token()
    info = token.get("userinfo") or oauth.google.userinfo()
    uid = upsert_user("google", info["sub"], info.get("email"),
                      info.get("name") or info.get("email"))
    session["user_id"] = uid
    return redirect("/")

@app.route("/auth/facebook/callback")
def auth_facebook_callback():
    oauth.facebook.authorize_access_token()
    resp = oauth.facebook.get("me?fields=id,name,email")
    info = resp.json()
    uid = upsert_user("facebook", info["id"], info.get("email"),
                      info.get("name") or info.get("email"))
    session["user_id"] = uid
    return redirect("/")

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")

# --------------------------------------------------------------------------
# Routes: JSON API
# --------------------------------------------------------------------------
@app.route("/api/me")
def api_me():
    user = current_user()
    if not user:
        return jsonify(error="not_authenticated"), 401
    return jsonify(id=user["id"], name=user["name"],
                   email=user["email"], provider=user["provider"],
                   is_admin=is_admin(user))

URL_RE = re.compile(r"^https?://", re.IGNORECASE)

def slugify(text):
    text = re.sub(r"[^A-Za-z0-9]+", "-", (text or "").strip()).strip("-").lower()
    return text[:60] or "track"

@app.route("/api/tracks", methods=["GET"])
def api_list_tracks():
    user = login_required_json()
    admin = is_admin(user)
    with db() as conn:
        if admin:
            tracks = conn.execute(
                """SELECT t.*, u.email AS owner_email, u.name AS owner_name
                   FROM tracks t JOIN users u ON u.id = t.user_id
                   ORDER BY t.created_at DESC"""
            ).fetchall()
        else:
            tracks = conn.execute(
                "SELECT * FROM tracks WHERE user_id=? ORDER BY created_at DESC",
                (user["id"],),
            ).fetchall()
        out = []
        for t in tracks:
            stems = conn.execute(
                "SELECT id, kind, filename, size FROM stems WHERE track_id=? ORDER BY kind",
                (t["id"],),
            ).fetchall()
            item = {
                "id": t["id"],
                "name": t["display_name"],
                "status": t["status"],
                "error": t["error"],
                "created_at": t["created_at"],
                "stems": [dict(s) for s in stems],
            }
            if t["status"] == "processing":
                p = get_progress(t["id"])
                item["progress"] = p["progress"] if p else None
                item["phase"] = p["phase"] if p else "Working…"
            if admin:
                item["owner"] = t["owner_name"] or t["owner_email"] or "unknown"
            out.append(item)
    return jsonify(tracks=out, is_admin=admin)

@app.route("/api/tracks", methods=["POST"])
def api_create_track():
    user = login_required_json()
    data = request.get_json(silent=True) or {}
    src_url = (data.get("url") or "").strip()
    name    = (data.get("name") or "").strip()

    if not URL_RE.match(src_url):
        return jsonify(error="Please provide a valid http(s) URL."), 400
    if not name:
        name = "Untitled track"

    track_id = uuid.uuid4().hex
    slug = f"{slugify(name)}-{track_id[:8]}"  # server-controlled, path-safe

    with _db_lock, db() as conn:
        conn.execute(
            """INSERT INTO tracks
               (id, user_id, source_url, display_name, slug, status, created_at, updated_at)
               VALUES (?,?,?,?,?, 'queued', ?, ?)""",
            (track_id, user["id"], src_url, name, slug, now_iso(), now_iso()),
        )
    JOB_QUEUE.put(track_id)
    return jsonify(id=track_id, status="queued"), 201

@app.route("/api/tracks/<track_id>", methods=["DELETE"])
def api_delete_track(track_id):
    user = login_required_json()
    with db() as conn:
        t = conn.execute(
            "SELECT id, user_id, status FROM tracks WHERE id=?", (track_id,)
        ).fetchone()
    if not t:
        abort(404)
    # Owner or admin only.
    if t["user_id"] != user["id"] and not is_admin(user):
        abort(403)
    # Avoid racing the worker mid-run.
    if t["status"] == "processing":
        return jsonify(error="This track is still processing — please wait until it finishes."), 409

    with _db_lock, db() as conn:
        conn.execute("DELETE FROM stems WHERE track_id=?", (track_id,))
        conn.execute("DELETE FROM tracks WHERE id=?", (track_id,))
    # Remove the stem files this app owns (leaves the splitter's raw output alone).
    dest_dir = STEMS_DIR / track_id
    try:
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
    except OSError:
        pass
    clear_progress(track_id)
    return jsonify(ok=True)

def _stem_for_current_user(stem_id):
    """Resolve a stem the logged-in user is allowed to access, or abort."""
    user = current_user()
    if not user:
        abort(401)
    with db() as conn:
        row = conn.execute(
            """SELECT s.path, s.kind, t.user_id, t.display_name
               FROM stems s JOIN tracks t ON t.id = s.track_id
               WHERE s.id = ?""",
            (stem_id,),
        ).fetchone()
    if not row:
        abort(404)
    # Ownership check — enforced from the session, never from the client.
    # Admins may access anyone's stems.
    if row["user_id"] != user["id"] and not is_admin(user):
        abort(403)
    path = Path(row["path"])
    if not path.exists():
        abort(410)  # gone — file was cleaned up
    return row, path

@app.route("/download/<stem_id>")
def download_stem(stem_id):
    row, path = _stem_for_current_user(stem_id)
    nice = f"{slugify(row['display_name'])}-{row['kind'].lower()}{path.suffix}"
    return send_file(str(path), as_attachment=True, download_name=nice)

@app.route("/stream/<stem_id>")
def stream_stem(stem_id):
    # Served inline (not as an attachment) so the browser's audio player can
    # play and seek it. send_file handles HTTP Range requests for scrubbing.
    row, path = _stem_for_current_user(stem_id)
    mt = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
    return send_file(str(path), mimetype=mt, as_attachment=False, conditional=True)

# --------------------------------------------------------------------------
# Background worker — runs the existing splitter, one job at a time
# --------------------------------------------------------------------------
JOB_QUEUE: "queue.Queue[str]" = queue.Queue()

# Live progress for in-flight jobs, kept in memory (cleared when a job ends).
# {track_id: {"progress": int|None, "phase": str}}
JOB_PROGRESS = {}
_progress_lock = threading.Lock()

def set_progress(track_id, pct, phase):
    with _progress_lock:
        JOB_PROGRESS[track_id] = {"progress": pct, "phase": phase}

def get_progress(track_id):
    with _progress_lock:
        return JOB_PROGRESS.get(track_id)

def clear_progress(track_id):
    with _progress_lock:
        JOB_PROGRESS.pop(track_id, None)

# Map each phase to a slice of the overall 0-100 bar so it moves monotonically.
_PHASE_RANGES = {
    "starting":  (1, 3),
    "download":  (3, 25),
    "load":      (25, 35),
    "separate":  (35, 95),
    "save":      (95, 99),
}
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")

def list_audio_files(root: Path):
    """Map of {resolved_path: mtime} for audio files under root (recursive)."""
    found = {}
    if not root.exists():
        return found
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
            try:
                found[str(p.resolve())] = p.stat().st_mtime
            except OSError:
                pass
    return found

def classify_kind(filename: str):
    low = filename.lower()
    if "vocal" in low and "instrumental" not in low and "no_vocal" not in low:
        return "Vocals"
    if "instrumental" in low or "no_vocal" in low or "no-vocal" in low:
        return "Instrumental"
    if "drum" in low:
        return "Drums"
    if "bass" in low:
        return "Bass"
    if "other" in low:
        return "Other"
    return Path(filename).stem.title()

def set_status(track_id, status, error=None):
    with _db_lock, db() as conn:
        conn.execute(
            "UPDATE tracks SET status=?, error=?, updated_at=? WHERE id=?",
            (status, error, now_iso(), track_id),
        )

def process_job(track_id):
    with db() as conn:
        t = conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not t:
        return
    set_status(track_id, "processing")
    set_progress(track_id, 1, "Starting…")

    started = time.time()
    before = list_audio_files(SEPARATED_DIR)

    cmd = [
        SPLITTER_PYTHON, SPLITTER_SCRIPT,
        t["source_url"],                # single argv item -> no shell injection
        "--name", t["slug"],
        "--mp3",
        "--model", DEMUCS_MODEL,
    ]

    # ---- launch and stream output so we can report progress ----
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(SPLITTER_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
    except FileNotFoundError:
        set_status(track_id, "error",
                   f"Could not run '{SPLITTER_PYTHON} {SPLITTER_SCRIPT}' in {SPLITTER_DIR}.")
        clear_progress(track_id)
        return

    output = collections.deque(maxlen=300)   # keep only the tail, for error messages
    phase = {"name": "starting", "label": "Starting…", "inner": 0.0}

    def overall():
        lo, hi = _PHASE_RANGES.get(phase["name"], (1, 3))
        frac = max(0.0, min(1.0, phase["inner"]))
        return int(lo + (hi - lo) * frac)

    def handle(line):
        low = line.lower()
        m = _PCT_RE.search(line)
        pct = float(m.group(1)) if m else None
        # Order matters: most specific first.
        if "[download]" in low and pct is not None:
            phase.update(name="download", label="Downloading audio", inner=pct / 100)
        elif "loading model" in low or "downloading model" in low or "download_model" in low:
            phase.update(name="load", label="Loading model",
                         inner=(pct / 100 if pct is not None else 0.0))
        elif "saving" in low or "writing" in low:
            phase.update(name="save", label="Saving stems", inner=0.0)
        elif pct is not None and ("|" in line or "it/s" in low or "demix" in low
                                  or "separat" in low or "infer" in low):
            phase.update(name="separate", label="Separating vocals & instrumental",
                         inner=pct / 100)
        elif pct is not None and phase["name"] == "separate":
            phase.update(inner=pct / 100)
        set_progress(track_id, overall(), phase["label"])

    def reader():
        buf = ""
        try:
            while True:
                ch = proc.stdout.read(1)
                if ch == "":
                    break
                if ch in ("\r", "\n"):
                    s = buf.strip()
                    buf = ""
                    if s:
                        output.append(s)
                        handle(s)
                else:
                    buf += ch
        except Exception:
            pass
        if buf.strip():
            output.append(buf.strip())

    rt = threading.Thread(target=reader, daemon=True)
    rt.start()

    timed_out = False
    try:
        proc.wait(timeout=JOB_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    rt.join(timeout=5)

    if timed_out:
        set_status(track_id, "error", "Timed out while splitting.")
        clear_progress(track_id)
        return
    if proc.returncode != 0:
        tail = "\n".join(list(output)[-12:])[-500:]
        set_status(track_id, "error", f"Splitter failed: {tail}")
        clear_progress(track_id)
        return

    set_progress(track_id, 97, "Saving stems")

    # New stems = audio files that appeared, or were rewritten, during the run.
    after = list_audio_files(SEPARATED_DIR)
    new_paths = [p for p, m in after.items() if p not in before or m >= started]
    if not new_paths:
        set_status(track_id, "error",
                   "Split finished but no stem files were found in the output folder.")
        clear_progress(track_id)
        return

    dest_dir = STEMS_DIR / track_id
    dest_dir.mkdir(parents=True, exist_ok=True)

    with _db_lock, db() as conn:
        for src in sorted(new_paths):
            src_p = Path(src)
            dest = dest_dir / src_p.name
            try:
                shutil.copy2(src_p, dest)
            except OSError:
                continue
            conn.execute(
                """INSERT INTO stems (id, track_id, kind, filename, path, size, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (uuid.uuid4().hex, track_id, classify_kind(src_p.name),
                 src_p.name, str(dest.resolve()), dest.stat().st_size, now_iso()),
            )
    set_status(track_id, "done")
    clear_progress(track_id)

def worker_loop():
    while True:
        track_id = JOB_QUEUE.get()
        try:
            process_job(track_id)
        except Exception as e:  # never let the worker thread die
            set_status(track_id, "error", f"Unexpected error: {e}")
            clear_progress(track_id)
        finally:
            JOB_QUEUE.task_done()

def start_worker_and_requeue():
    init_db()
    # On restart, re-queue anything that didn't finish.
    with _db_lock, db() as conn:
        conn.execute("UPDATE tracks SET status='queued' WHERE status='processing'")
        pending = conn.execute(
            "SELECT id FROM tracks WHERE status='queued' ORDER BY created_at"
        ).fetchall()
    threading.Thread(target=worker_loop, daemon=True).start()
    for row in pending:
        JOB_QUEUE.put(row["id"])

start_worker_and_requeue()

if __name__ == "__main__":
    # Single-process so the in-memory queue + worker live alongside requests.
    # Point your Cloudflare Tunnel at http://127.0.0.1:<PORT>.
    app.run(host="127.0.0.1", port=PORT, threaded=True)
