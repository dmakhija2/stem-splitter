# Architecture & design rationale

Read this before changing the worker, progress parsing, stem discovery, auth, or data
model. Each choice here solved a specific problem; the notes explain *why* so you don't
reintroduce a fixed bug.

## Table of contents
1. Where the model runs (pull vs. push, and why the app shells out)
2. The single-worker job queue
3. Snapshot-diff stem discovery
4. Live progress by streaming the subprocess
5. Data model
6. Auth, sessions, and ownership
7. The admin model
8. Serving files: download vs. stream
9. Deployment behind a Cloudflare Tunnel

## 1. Where the model runs

The web app **never** runs the separation model. It launches an external `split_audio.py`
as a subprocess and indexes the output. Reasons:

- Audio separation (Demucs / audio-separator / Roformer) drags in heavy, environment- and
  hardware-specific dependencies (torch, model weights, ffmpeg). Keeping them out of the
  web process makes the app portable and lets users reuse a separation script they already
  trust and have tuned.
- The work is long-running and CPU/GPU-bound, which must not happen inside a request.

Two ways to connect a local machine to a public front end:
- **Pull model**: the machine polls a cloud queue for jobs (no inbound connection needed).
- **Push model**: a tunnel exposes the machine as an HTTPS endpoint and the front end calls it.

This app uses the **push model via Cloudflare Tunnel** because the whole app *is* the local
process — the tunnel publishes `127.0.0.1:8000` directly, so there's no separate cloud tier
to build. The machine still makes no inbound connections of its own; the tunnel daemon
(`cloudflared`) maintains an outbound connection to Cloudflare.

## 2. The single-worker job queue

Jobs run **one at a time** on a single background thread fed by an in-process
`queue.Queue`. This is deliberate, not a limitation: separation is memory-heavy, and running
two at once on one machine causes model-memory contention and slowdowns. Serialization is
the correct amount of concurrency for one box.

- Submitting a track inserts a `queued` row and enqueues the id; the request returns
  immediately.
- On restart, any `processing` rows are reset to `queued` and all `queued` jobs are
  re-enqueued, so nothing is lost.
- `process_job` checks the track still exists before working, so deleting a queued track is
  safe (the worker just skips it).
- The worker's loop never dies: an unexpected exception marks the track `error` and clears
  progress, then continues.

To scale later, the same pull-style shape lets you add more machines as additional workers
with no architecture change — but for one machine, keep it serial.

## 3. Snapshot-diff stem discovery

The app finds a job's output by listing audio files under `SEPARATED_DIR` **before** the run
and **after**, then treating any new or newly-modified files as this job's stems. It copies
them into a per-track folder it controls (`STEMS_DIR/<track_id>/`) and records them in SQLite.

Why this instead of parsing the splitter's output paths: it makes the app **backend- and
naming-agnostic**. Whatever the splitter names its files or however it nests them, as long as
they land under `separated/`, they're found. This is what lets Demucs, audio-separator, and
Roformer models all work without app changes. It relies on the single-worker design (no two
jobs writing at once), which is another reason to keep the queue serial.

Stem "kind" (Vocals / Instrumental / Drums / Bass / Other) is inferred from the filename;
unknown names fall back to the title-cased file stem.

## 4. Live progress by streaming the subprocess

`subprocess.run` is blocking and only returns output at the end — useless for progress. So
the worker uses `subprocess.Popen` with `stdout=PIPE, stderr=STDOUT` and a **reader thread**:

- The reader reads the merged stream and splits on **both `\n` and `\r`**. This matters
  because tqdm (used by audio-separator) updates its bar in place with carriage returns; a
  plain line iterator would only yield at the very end.
- Each line is matched for a percentage and for phase keywords. Phases map to slices of an
  overall 0–100 bar so it moves monotonically:
  `download (3–25) → load model (25–35) → separate (35–95) → save (95–99)`.
  yt-dlp's `[download] NN%` drives the download slice; the separator's tqdm `NN%` drives the
  separate slice.
- Progress is kept in an **in-memory dict** keyed by track id (guarded by a lock), not the
  DB — it changes many times per second and is ephemeral. The API merges it into processing
  tracks; it's cleared when the job ends.
- **Timeout** is enforced by `proc.wait(timeout=...)` in the worker (not in the reader): on
  timeout the process is killed, which EOFs the pipe and ends the reader.
- The design degrades gracefully: if a future separator version changes its log format and
  the percentage regex misses, the phase labels still advance, so the user still sees
  meaningful progress.

`PYTHONUNBUFFERED=1` is set in the child env so output arrives promptly.

## 5. Data model (SQLite)

```
users(id, provider, provider_user_id, email, name, created_at)   UNIQUE(provider, provider_user_id)
tracks(id, user_id→users, source_url, display_name, slug, status, error, created_at, updated_at)
stems(id, track_id→tracks, kind, filename, path, size, created_at)
```

- A user is keyed by `(provider, provider_user_id)` — the stable subject id from the OAuth
  provider — so the same person is one row across logins. Email/name are updated on each login.
- `status` is `queued | processing | done | error`.
- `slug` is a server-generated, path-safe name passed to the splitter's `--name`; the user's
  free-text name is stored separately as `display_name` (never used to build filesystem paths).

## 6. Auth, sessions, and ownership

- OAuth via Authlib: Google through OIDC discovery; Facebook through the Graph API (fetch
  `me?fields=id,name,email`). Redirect URIs are built from `PUBLIC_BASE_URL` so they match
  what's registered.
- Sessions are signed cookies. **`SameSite=Lax` + `Secure`** are required: `Secure` because
  the tunnel is HTTPS, and `Lax` (not `Strict`) so the cookie survives the top-level redirect
  back from the provider — otherwise Authlib raises `mismatching_state` (CSRF) because the
  `state` it stored in the session isn't there on the callback.
- **`ProxyFix`** wraps the WSGI app so forwarded scheme/host/for headers from the tunnel are
  trusted.
- Every data route (`/api/tracks`, `/download`, `/stream`, delete) resolves the current user
  from the session and filters/authorizes from that — **never** from an id supplied by the
  client. This is what guarantees one user can't see or fetch another's stems.
- `ALLOWED_EMAILS`, if set, gates login to a fixed list (useful while testing a public URL).

## 7. The admin model

Admin is not a DB flag — it's membership in the `ADMIN_EMAILS` env set, checked against the
logged-in user's email. An admin:
- sees **all** tracks in the listing (joined with the owner's name/email for display),
- may download, stream, and delete **any** track.

Keeping admin in config (not the DB) means you can grant/revoke by editing `.env` and
restarting, with no migration.

## 8. Serving files: download vs. stream

Two routes share one ownership check:
- `/download/<stem_id>` → `send_file(..., as_attachment=True, download_name=...)` forces a save.
- `/stream/<stem_id>` → `send_file(..., as_attachment=False, mimetype=..., conditional=True)`
  serves inline so an HTML5 `<audio>` element can play it. `conditional=True` enables HTTP
  range responses (206), which is what makes the player's scrubber/seek work.

## 9. Deployment behind a Cloudflare Tunnel

- The app binds to `127.0.0.1:<PORT>`; the tunnel publishes it at the public hostname.
- The tunnel is typically installed as a background service (`cloudflared service install
  <token>`). Don't run `cloudflared tunnel run <name>` in that setup — it errors. Manage the
  service instead (status via `pgrep -fl cloudflared`).
- `app.run()` (dev server) is fine for a personal tunnel. For heavier use, run under
  `gunicorn` with a **single** worker (`--workers 1`) so the in-memory queue and worker stay
  in one process; scaling beyond that means moving the queue/progress to SQLite or Redis.
