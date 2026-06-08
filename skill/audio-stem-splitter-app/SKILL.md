---
name: audio-stem-splitter-app
description: >
  Build a self-hosted web app where users sign in with Google or Facebook, submit a
  URL (e.g. a YouTube link), have the audio separated into stems (vocals / instrumental)
  by a model running on a local machine, and then download or play the results — with
  per-user libraries, live progress, in-browser players, delete, and an admin who sees
  everyone's tracks. Use this skill whenever the user wants to build an audio stem
  splitter, vocal remover, karaoke / instrumental generator, or any web front-end around
  a local audio-separation tool (Demucs, audio-separator, BS-Roformer, MelBand Roformer),
  ESPECIALLY when it involves social/OAuth login, a single-machine worker behind a
  Cloudflare Tunnel, per-user storage and downloads, progress display, in-browser audio
  playback, or registering Google/Facebook OAuth apps. Also use it for adding login,
  per-user track indexing, a job queue, progress, playback, or delete to an existing
  separation script.
---

# Audio Stem Splitter Web App

This skill builds a small, production-shaped Flask app that wraps an **existing local
audio-separation script** with login, a per-user library, a job queue, live progress,
in-browser players, downloads, delete, and an admin view. It is designed to be published
through a **Cloudflare Tunnel** so the machine doing the heavy audio work never needs an
open port or to be a public web server.

The single most important design choice: **the app does not run the model itself.** It
shells out to a separate `split_audio.py` and indexes whatever stems land in a `separated/`
folder. This keeps the heavy, environment-specific audio dependencies out of the web app
and lets people reuse a separation script they already have.

## What you're building

```
Browser ──HTTPS──▶ Cloudflare Tunnel ──▶ http://127.0.0.1:8000  (this Flask app)
                                              │
                                              ├─ SQLite           (users / tracks / stems index)
                                              ├─ split_audio.py    (the actual separation, shelled out)
                                              └─ web_stems/        (per-track downloadable files)
```

Features: Google + Facebook OAuth (Authlib); per-user library (each track owned by its
creator); admin-by-email view of all tracks; a single background worker processing one
job at a time; live progress streamed from the splitter's stdout; inline HTML5 audio
players with range-request seeking; per-track download; owner/admin delete; a demo
disclaimer; all access ownership-checked server-side from the session.

## Build procedure

The proven reference implementation is bundled in `assets/`. The fastest correct path is
to **scaffold from the assets, then adapt**, rather than writing from scratch. Read each
asset before copying so you understand it and can adjust it to the user's needs.

1. **Scaffold the project layout:**
   ```
   <project>/
   ├── app.py                  # from assets/app.py — the whole web app
   ├── split_audio.py          # from assets/split_audio.py — reference splitter (replace if the user has one)
   ├── templates/index.html    # from assets/templates/index.html — single-page UI
   ├── requirements.txt        # from assets/requirements.txt
   ├── .env.example            # from assets/.env.example
   └── .gitignore              # from assets/gitignore.txt  (rename to .gitignore)
   ```

2. **If the user already has a separation script**, keep theirs and do NOT overwrite it.
   The app only relies on this contract (see "The splitter contract" below). Confirm the
   script's command-line shape and its output directory, and set `SPLITTER_*` / `SEPARATED_DIR`
   in `.env` accordingly.

3. **Adapt to the request.** Common variations the user may want: a different separation
   backend or model; file upload instead of (or in addition to) URL; more stems than
   vocals/instrumental; a per-track model dropdown; an allow-list; retention/cleanup of old
   stems. The reference app handles URL submission, 2-stem display via generic stem
   discovery, admin, progress, players, and delete out of the box.

4. **Read `references/architecture.md`** before changing the worker, progress parsing, stem
   discovery, or auth — it explains *why* each piece is built the way it is, so you don't
   reintroduce a bug that was already solved.

5. **Walk the user through setup** using `references/oauth-setup.md` (OAuth app registration,
   the Cloudflare Tunnel, and `.env`). This is the part that consumes the most real time, so
   front-load it and be precise about exact-match requirements.

6. **Verify** by running `python app.py` locally and exercising: login → submit → progress →
   ready with two players → download → delete. If you have a sandbox, test with a fake
   `split_audio.py` that just writes two files into `separated/<name>/` so you can validate
   the web flow without a GPU.

## The splitter contract

The app invokes the splitter as a subprocess:

```bash
<SPLITTER_PYTHON> <SPLITTER_SCRIPT> "<url>" --name <slug> --mp3 --model <model>
```

The **only** requirement is that the script writes the resulting stem audio files somewhere
under `SEPARATED_DIR`. The app discovers them by snapshotting that folder before and after
the run and treating any new/changed audio files as this job's stems — so the script's exact
naming and subfolder layout don't matter. This is what makes the app backend-agnostic
(Demucs, audio-separator, BS-Roformer, etc. all work unchanged).

## Critical gotchas (these were all learned the hard way — honor them)

- **OAuth redirect URIs must match `PUBLIC_BASE_URL` exactly**, character for character:
  same scheme (`https`), same host, no trailing slash. The app builds redirect URIs from
  `PUBLIC_BASE_URL`, so a mismatch with what's registered in the Google/Facebook console
  causes `redirect_uri_mismatch`. The tunnel hostname must be **stable** (a named tunnel),
  not a random `*.trycloudflare.com` URL that changes on restart.
- **Behind the tunnel, trust forwarded headers** (`ProxyFix`) and set session cookies
  `Secure` + `SameSite=Lax`. `Lax` (not `Strict`) is required or the OAuth callback loses
  the session cookie and you get a `mismatching_state` CSRF error.
- **audio-separator model names ≠ Demucs model names.** Passing a Demucs name like
  `htdemucs_ft` to audio-separator fails with "not found in supported model files". For
  audio-separator use a real registry filename, e.g. `model_bs_roformer_ep_317_sdr_12.9755.ckpt`.
  List valid names with `audio-separator --list_models`. Make `--model` configurable via env.
- **Separation is slow → everything is async.** Submitting returns immediately; a single
  background worker thread processes one job at a time (also avoids model-memory contention).
  Never try to separate inside the request.
- **Live progress requires streaming the subprocess**, not `subprocess.run`. Use `Popen`
  with a reader thread that splits on both `\n` and `\r` (tqdm uses `\r`), parses the
  percentages yt-dlp and the separator already print, and maps phases to slices of an
  overall 0–100 bar. Enforce the timeout with `proc.wait(timeout=...)` in the worker while
  the reader thread drains output. Keep progress in memory (not the DB).
- **Players need an inline streaming route**, separate from download. Download forces
  `as_attachment=True`; playback needs `as_attachment=False` with the right mimetype and
  `conditional=True` so HTTP range requests (seeking) work.
- **Enforce ownership on every file route from the session**, never from anything the
  client sends. Admin is identified purely by membership in `ADMIN_EMAILS`; admins bypass
  the per-user filter for listing, download, stream, and delete.
- **Don't delete a track while it's `processing`** — return 409, or the worker races a
  half-written job. Delete removes DB rows and the app's per-track stem folder only; leave
  the splitter's raw `separated/` output alone.
- **Secrets live only in `.env`**, which is git-ignored. Never commit `.env`, the SQLite DB,
  `web_stems/`, `separated/`, the model cache, or the virtualenv. If a secret is ever
  exposed, rotate it.
- **`python-dotenv` must be installed** or `.env` is silently ignored. When `pip` isn't on
  PATH, use `python -m pip install ...`. Run the app inside the same virtualenv as the
  splitter so it can invoke it.

## Configuration

All config is environment variables (see `assets/.env.example`). Essentials: `SECRET_KEY`
(random, signs cookies), `PUBLIC_BASE_URL` (the tunnel URL), `GOOGLE_CLIENT_ID/SECRET`,
`FACEBOOK_CLIENT_ID/SECRET`, `ADMIN_EMAILS` (comma-separated admin emails), `ALLOWED_EMAILS`
(optional login allow-list), `SPLITTER_DIR/PYTHON/SCRIPT`, `DEMUCS_MODEL` (passed to
`--model`), and `SEPARATED_DIR/STEMS_DIR/DB_PATH`.

## Reference files

- `references/architecture.md` — Why each component is built the way it is: the pull-vs-push
  decision, the single-worker queue, snapshot-diff stem discovery, the progress-streaming
  design, the data model, auth/ownership, and the admin model. Read before modifying internals.
- `references/oauth-setup.md` — Step-by-step Google and Facebook OAuth app registration
  (current consoles), the Cloudflare Tunnel relationship, `.env` wiring, and a troubleshooting
  guide for the common login failures (redirect mismatch, Facebook domain gate, "app not
  verified", missing email). Use this to walk the user through go-live.

## Assets

- `assets/app.py` — Complete Flask app (auth, API, job queue, progress, players, delete, admin).
- `assets/split_audio.py` — Reference splitter (yt-dlp + audio-separator). Replace with the
  user's own if they have one; only the splitter contract matters.
- `assets/templates/index.html` — Single-page UI (vanilla JS): login, submit form, library
  with live progress, inline players, downloads, delete, admin labels, disclaimer.
- `assets/requirements.txt` — Web-app dependencies (Flask, Authlib, requests, python-dotenv).
- `assets/.env.example` — Configuration template.
- `assets/gitignore.txt` — Rename to `.gitignore`; keeps secrets and data out of version control.
