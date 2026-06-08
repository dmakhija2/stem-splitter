# Stem Splitter

A small self-hosted web app that puts a clean login + request + download/play UI
in front of a local audio source-separation pipeline. Users sign in with Google
or Facebook, submit a URL (e.g. a YouTube link), and the app splits it into stems
(vocals / instrumental) on the machine and serves them back — each user sees only
their own library, with an admin who can see everyone's.

It's designed to be published through a Cloudflare Tunnel, so the machine doing
the heavy audio work never needs to be a public web server or have an open port.

> **Demo / trial project.** Provided as-is, with no warranty. You are responsible
> for the rights to any content you process — don't run copyrighted material you
> aren't authorized to use.

## Features

- **Social login** with Google and Facebook (OAuth 2.0 via Authlib).
- **Per-user library** — each track is owned by the user who created it; people
  only see and download their own.
- **Admin view** — designated admin emails see *all* users' tracks (labelled by
  owner) and can download or delete any of them.
- **Background job queue** — requests are processed one at a time by a single
  worker thread (the right amount of concurrency for one machine).
- **Live progress** — the worker streams the splitter's output and shows real
  phases (Downloading → Loading model → Separating → Saving) with a percentage.
- **In-browser players** — every finished stem has an inline audio player (with
  seeking via HTTP range requests) plus a download link.
- **Delete** — owners can delete their own tracks; admins can delete any. Removes
  both the database records and the stem files on disk.
- **Cloudflare Tunnel friendly** — binds to localhost; the tunnel publishes it.

## Architecture

```
Browser ──HTTPS──▶ Cloudflare Tunnel ──▶ http://127.0.0.1:8000  (this Flask app)
                                              │
                                              ├─ SQLite           (users / tracks / stems index)
                                              ├─ split_audio.py    (the actual separation, shelled out)
                                              └─ web_stems/        (per-track downloadable files)
```

The Flask app handles auth, the per-user index, the job queue, progress, and
serving files. It never runs the model itself — it calls `split_audio.py` as a
subprocess and indexes whatever stems land in the `separated/` folder.

## Requirements

- Python 3.10+ (3.12 recommended)
- For the splitter (`split_audio.py`): `yt-dlp`, `audio-separator`, and `ffmpeg`
- A domain/tunnel for OAuth redirect URIs (a Cloudflare Tunnel works well)

## Setup

### 1. Install

```bash
git clone <your-repo-url> splitter
cd splitter
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# Splitter dependencies (heavy; skip if your environment already has them):
pip install audio-separator yt-dlp
cp .env.example .env
```

Generate a secret for `.env`:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

### 2. Register OAuth apps

Both providers need your public URL. Replace `splitter.example.com` with yours.

**Google** — [Google Cloud Console](https://console.cloud.google.com/auth/clients)
→ create an OAuth client (Web application).
- Authorized redirect URI: `https://splitter.example.com/auth/google/callback`

**Facebook** — [developers.facebook.com](https://developers.facebook.com) →
create an app → add Facebook Login.
- Valid OAuth Redirect URI: `https://splitter.example.com/auth/facebook/callback`
- Add the bare domain (`splitter.example.com`) under App Domains.
- Works for you and test users in Development mode; going public requires App
  Review (privacy policy, app icon, the `email` permission, etc.).

You can configure just one provider — the other button reports "not configured".

### 3. Configure `.env`

Fill in the values (see `.env.example` for the full list). The essentials:

| Variable | What it is |
|---|---|
| `SECRET_KEY` | Random string for signing session cookies |
| `PUBLIC_BASE_URL` | Your public URL, e.g. `https://splitter.example.com` (must match the OAuth redirect URIs) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | From Google Cloud Console |
| `FACEBOOK_CLIENT_ID` / `FACEBOOK_CLIENT_SECRET` | From Facebook for Developers |
| `ADMIN_EMAILS` | Comma-separated emails that get the admin view |
| `ALLOWED_EMAILS` | Optional allow-list; if set, only these may log in |
| `SPLITTER_DIR` / `SPLITTER_PYTHON` / `SPLITTER_SCRIPT` | Where and how to run the splitter |
| `DEMUCS_MODEL` | Model name passed to the splitter's `--model` |
| `SEPARATED_DIR` / `STEMS_DIR` / `DB_PATH` | Storage locations (sensible defaults under `SPLITTER_DIR`) |

### 4. Run

```bash
python app.py            # serves on http://127.0.0.1:8000
```

Point your Cloudflare Tunnel at `http://127.0.0.1:8000` and open your public URL.

## The `split_audio.py` contract

The app calls your splitter as:

```bash
python3.12 split_audio.py "<url>" --name <slug> --mp3 --model <model>
```

The only requirement is that it writes the resulting stem audio files somewhere
under the `separated/` directory — the app detects them by diffing that folder
before and after the run, so naming/layout is up to you. A working reference
implementation (yt-dlp + audio-separator) is included as `split_audio.py`;
replace it with your own if you have one.

## Project structure

```
.
├── app.py                # Flask app: auth, API, job queue, progress, serving
├── split_audio.py        # Reference splitter (download + separate)
├── templates/
│   └── index.html        # Single-page UI (vanilla JS)
├── requirements.txt      # Web-app dependencies
├── .env.example          # Configuration template
└── .gitignore
```

## Security notes

- **Secrets live in `.env`, which is git-ignored** — never commit it. If a secret
  is ever exposed, rotate it (Google client secret, Facebook app secret, tunnel
  token, `SECRET_KEY`).
- **It's public once tunnelled.** Anyone who logs in can run jobs on the machine.
  Use `ALLOWED_EMAILS` to restrict access while testing.
- Downloads, playback, and deletes are all ownership-checked server-side from the
  session — a user can never access another user's stems.
- **Delete is permanent** (files + records, no trash).
- `app.py` uses Flask's development server, which is fine behind a personal
  tunnel. For heavier use, run it under `gunicorn` with a **single** worker
  (`--workers 1`) so the in-memory job queue stays in one process.

## License

No license is included; add one if you intend to share this publicly.
# stem-splitter
