# OAuth & tunnel setup + troubleshooting

This is the part of the build that consumes the most real time. Walk the user through it
carefully and be exact about the match requirements. Substitute the user's real public
hostname everywhere `your-app.example.com` appears.

## The hostname must be stable

The OAuth redirect URI and `PUBLIC_BASE_URL` are fixed strings that must match. So the public
hostname must not change between restarts:
- **Good:** a named Cloudflare Tunnel mapped to a hostname on a domain you control
  (`your-app.example.com`).
- **Bad:** a quick tunnel (`cloudflared tunnel --url ...`) that prints a random
  `*.trycloudflare.com` URL each run — you'd have to re-register the redirect every time.

`PUBLIC_BASE_URL` in `.env` and the redirect URIs in both consoles must all use this exact
hostname, `https`, and no trailing slash.

## Cloudflare Tunnel relationship

The app listens on `http://127.0.0.1:8000`. The tunnel forwards the public hostname to that
local address, so the machine needs no open inbound port.

- If installed as a background service (`sudo cloudflared service install <token>`), it runs
  on its own. **Do not** run `cloudflared tunnel run <name>` in that setup — it fails with a
  certificate error. Check it with `pgrep -fl cloudflared`.
- The tunnel **token** is a secret; never paste it where it can leak, and rotate it if exposed.

## Google

Order matters: configure the consent screen first, then create the client.

1. In the Google Cloud Console (`console.cloud.google.com`), create or select a project.
2. Configure the consent screen / branding (under the "Google Auth Platform" section in the
   current console): app name, support email, developer contact. User type **External**.
3. While the app is unverified, only listed test users can log in — add the user's account
   under Audience / Test users, or login is blocked with "app not verified".
4. Go to the **Clients** page → Create Client → **Web application**.
5. Under **Authorized redirect URIs**, add exactly:
   `https://your-app.example.com/auth/google/callback`
   Leave **Authorized JavaScript origins** empty (this app uses the server-side flow, not the
   browser token flow).
6. Create, then copy the **Client ID** and **Client secret** into `.env` as
   `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.

Google has no review hurdle for basic profile/email on test users, so it's the easier
provider to get working first.

## Facebook (Meta)

1. `developers.facebook.com` → My Apps → Create App. Pick the use case for authenticating
   users with Facebook Login; step through the prompts (you can skip connecting a Business).
2. Ensure the **Facebook Login** product is added.
3. Open the product's **Settings** (Client OAuth Settings). Set **Client OAuth Login** and
   **Web OAuth Login** to Yes. In **Valid OAuth Redirect URIs** add and **save**:
   `https://your-app.example.com/auth/facebook/callback`
   (HTTPS is required — the tunnel provides it.)
4. In **App settings → Basic**, add the bare domain (no scheme) under **App Domains**:
   `your-app.example.com`  — and add a **Website** platform with Site URL
   `https://your-app.example.com`. Save. Both the domain and a matching Website platform are
   usually needed before the login dialog will load.
5. Copy the **App ID** and (click Show) **App Secret** into `.env` as `FACEBOOK_CLIENT_ID` /
   `FACEBOOK_CLIENT_SECRET`.

Facebook specifics to expect:
- The app starts in **Development mode**, which works for the developer and any test users —
  enough to test. Going public requires flipping to Live.
- Getting users' **email** in production requires upgrading the `email` permission to
  Advanced Access via App Review (and a privacy policy URL, app icon, category). In dev mode
  with test users, email already works.

Facebook is significantly fussier than Google. It's reasonable to ship with Google first and
add Facebook later; nothing in the app depends on having both. The reference UI shows a
provider's button only when its credentials are configured, so a Google-only deploy looks
intentional.

## `.env` wiring (the parts that must agree)

```
PUBLIC_BASE_URL=https://your-app.example.com        # no trailing slash
GOOGLE_CLIENT_ID=...                                # from Google console
GOOGLE_CLIENT_SECRET=...                            # from Google console (mind the spelling!)
FACEBOOK_CLIENT_ID=...                              # App ID
FACEBOOK_CLIENT_SECRET=...                          # App Secret
SECRET_KEY=...                                      # python -c "import secrets; print(secrets.token_hex(32))"
ADMIN_EMAILS=you@example.com                        # who gets the admin view
```

After any `.env` change, restart the app (the dev server doesn't hot-reload env).

## Troubleshooting the common failures

**`redirect_uri_mismatch` (Google) / redirect not allowed (Facebook).**
The redirect string registered in the console doesn't byte-match what the app sent. Check
`http` vs `https`, a stray trailing slash, and that the console value equals
`PUBLIC_BASE_URL` + `/auth/<provider>/callback`. You can read the actual URL the app sent
from the address bar of the consent page (`...client_id=...&redirect_uri=...`) — the
`client_id` and `redirect_uri` there are not secrets and are safe to inspect.

**"Access blocked / app not verified" (Google).**
The login account isn't a registered test user on an unverified app. Add it under
Audience / Test users.

**Facebook "Can't load URL: domain not included".**
Two separate gates: the **Valid OAuth Redirect URIs** list (exact callback) *and* **App
Domains** (bare domain) + a **Website** platform. A common trap is that the value looks
entered but was never **saved** — reload the settings page and confirm the value survives the
reload. If a save shows a blank screen, hard-reload; it may have saved anyway.

**`mismatching_state` / CSRF on the callback.**
Almost always a side effect of the provider bouncing back with an error (e.g. the Facebook
domain gate) instead of a real login, so the `state` didn't round-trip. Fix the provider-side
error and it clears. If it happens on otherwise-correct logins, check the session cookie is
`SameSite=Lax` (not `Strict`) and `Secure`, and that `ProxyFix` is applied.

**"model not found in supported model files".**
Not an auth issue — the splitter was handed a model name its backend doesn't recognize (e.g.
a Demucs name given to audio-separator). Use a valid registry name and make it configurable
(`DEMUCS_MODEL`); list options with `audio-separator --list_models`.

**`.env` ignored / app uses defaults.**
`python-dotenv` isn't installed. Install it (`python -m pip install python-dotenv`, or the
whole `requirements.txt`) and restart. Also make sure you're running the OAuth app file, not
some older variant.
