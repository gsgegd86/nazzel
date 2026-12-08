# نزّل — video & audio downloader


Paste a public Facebook, TikTok or Instagram link, get the video or the audio in
several qualities with the real file size shown for each.


## Stack
- FastAPI + yt-dlp + ffmpeg + curl_cffi, packaged as a Docker image
- One static page (no build step, no external assets), Arabic RTL + English toggle
- Files are streamed through the server with a signed, expiring token, so the
  phone always gets a proper filename. Video-only DASH renditions are muxed with
  the audio track on the fly (ffmpeg -c copy). TikTok links whose CDN refuses a
  bare request are re-fetched through yt-dlp's own session.


## Run locally
    pip install -r requirements.txt
    uvicorn app:app --port 8000
    open http://127.0.0.1:8000


## Deploy on Render (free)
1. Push this repo to GitHub.
2. dashboard.render.com -> New -> Web Service -> pick the repo.
3. Render reads `Dockerfile`, choose the **Free** plan, Deploy.


`render.yaml` does the same as a Blueprint. Set `APP_SECRET` to any random string
(Render can generate it) so download links cannot be forged.


## Environment
| var | default | meaning |
| --- | --- | --- |
| APP_SECRET | dev value | HMAC key for download tokens — set a real one |
| DELIVERY | proxy | `proxy` streams through the server (proper filenames); `redirect` sends the phone to the CDN (zero server bandwidth, but Android opens a player instead of saving) |
| MAX_MERGE_MB | 200 | largest video that will be muxed with audio |


## Limits worth knowing
- Private / login-walled posts are refused with a clear message.
- Free Render instance: 512 MB RAM, 0.1 CPU, spins down after 15 idle minutes
  (~1 min cold start, the UI says so), 5 GB egress per month.
- ffmpeg is only used for the merge path; plain progressive files stream untouched.


## Installable (PWA)
- `static/manifest.webmanifest` — name, short name, standalone display, theme #ff2d78,
  icons 192/512 plus a 512 maskable, `start_url` `/`.
- `static/sw.js` — caches the app shell only. `/api/`, `/f/` and `/healthz` are never
  intercepted or cached, so downloads always come live.
- Routes `/manifest.webmanifest`, `/sw.js` (with `Service-Worker-Allowed: /`) and
  `/icons/*` are served by the app.
- No push notifications, no background sync.
On Android: open the site in Chrome → menu → "Add to Home screen" / Install app.

## Two deployments from this repo

| | Docker / Render | Vercel |
| --- | --- | --- |
| Entry point | `app.py` (FastAPI + uvicorn) | `api/index.py` (the same app as an ASGI function) |
| Config | `Dockerfile`, `render.yaml` | `vercel.json`, `pyproject.toml` |
| Delivery mode | `proxy` or `redirect` | `redirect` only |
| ffmpeg | used for the merge path | none: merged options are dropped |

**Live: https://vnazzel.vercel.app** - the Vercel deployment is the one running. Vercel builds
from `api/index.py`, reuses `static/` from the repo root, and needs `APP_SECRET` and
`DELIVERY=redirect` in the project environment.

Known limitation on Vercel: TikTok links resolve, but TikTok's media CDN refuses datacenter
IPs, so the file cannot be fetched server-side there. Instagram and Facebook redirect to
their CDNs and download normally.
