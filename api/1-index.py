"""نزّل — video/audio downloader API (Facebook, TikTok, Instagram).

Resolves a public post link with yt-dlp and returns real download options
with byte sizes. Files are delivered through a signed, expiring token.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel

try:
    import yt_dlp
except Exception as exc:  # pragma: no cover
    raise SystemExit("yt-dlp is required: pip install yt-dlp") from exc

APP_SECRET = os.environ.get("APP_SECRET", "nazzel-dev-secret-change-me")
DELIVERY = os.environ.get("DELIVERY", "redirect")  # proxy | redirect
MAX_MERGE_MB = int(os.environ.get("MAX_MERGE_MB", "200"))
_HERE = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = next((d for d in (_HERE, os.path.dirname(_HERE), "/var/task") if os.path.isfile(os.path.join(d, "static", "index.html"))), _HERE)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

app = FastAPI(title="nazzel")
_probe_lock = threading.Semaphore(2)
_head_pool = ThreadPoolExecutor(max_workers=6)


def _has_cffi() -> bool:
    try:
        import curl_cffi  # noqa: F401
        return True
    except Exception:
        return False


YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "skip_download": True,
    "noprogress": True,
    "socket_timeout": 25,
    "retries": 2,
    "nocheckcertificate": True,
    "extractor_retries": 2,
}
if _has_cffi():
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        YDL_OPTS["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        YDL_OPTS.pop("impersonate", None)


# ---------------------------------------------------------------- tokens
def sign(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(APP_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return body + "." + sig


def unsign(token: str) -> dict:
    try:
        body, sig = token.rsplit(".", 1)
        want = hmac.new(APP_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, want):
            raise ValueError("bad signature")
        pad = "=" * (-len(body) % 4)
        data = json.loads(base64.urlsafe_b64decode(body + pad))
    except Exception:
        raise ValueError("bad token")
    if data.get("e", 0) < time.time():
        raise ValueError("expired")
    return data


# ---------------------------------------------------------------- helpers
def human_bytes(n):
    if not n:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return (f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}")
        n /= 1024.0


def _cffi():
    try:
        from curl_cffi import requests as creq
        return creq
    except Exception:
        return None


def _merge_headers(headers: dict | None, range_header: str | None = None) -> dict:
    hdrs = {"User-Agent": UA, "Accept-Encoding": "identity"}
    for k, v in (headers or {}).items():
        if k.lower() not in ("host", "content-length", "accept-encoding"):
            hdrs[k] = v
    if range_header:
        hdrs["Range"] = range_header
    return hdrs


def head_size(url: str, headers: dict | None = None):
    """Real Content-Length from the CDN, when yt-dlp does not report a size."""
    hdrs = _merge_headers(headers)
    creq = _cffi()
    try:
        if creq is not None:
            r = creq.head(url, headers=hdrs, impersonate="chrome", timeout=12,
                          allow_redirects=True)
            if r.status_code != 200:
                return None
            cl = r.headers.get("content-length") or r.headers.get("Content-Length")
        else:
            req = urllib.request.Request(url, method="HEAD")
            for k, v in hdrs.items():
                req.add_header(k, v)
            with urllib.request.urlopen(req, timeout=12) as resp:
                cl = resp.headers.get("Content-Length")
        if not (cl and str(cl).isdigit()):
            return None
        size = int(cl)
        return size if size >= 1024 else None
    except Exception:
        return None


class _Stream:
    """Uniform reader over a curl_cffi or urllib response."""

    def __init__(self, resp, cffi: bool):
        self._resp = resp
        self._cffi = cffi
        self._it = resp.iter_content(262144) if cffi else None

    def read(self, n: int = -1):
        if self._cffi:
            try:
                return next(self._it)
            except StopIteration:
                return b""
        return self._resp.read(n)

    @property
    def status(self):
        return self._resp.status_code if self._cffi else self._resp.status

    @property
    def headers(self):
        return self._resp.headers

    def close(self):
        try:
            self._resp.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def safe_name(text: str, limit: int = 70) -> str:
    text = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", text or "").strip()
    text = re.sub(r"\s+", " ", text)
    return text[:limit].strip() or "video"


def platform_of(info: dict) -> str:
    key = (info.get("extractor_key") or info.get("extractor") or "").lower()
    if "tiktok" in key:
        return "tiktok"
    if "instagram" in key:
        return "instagram"
    if "facebook" in key:
        return "facebook"
    return "other"


def quality_of(f: dict):
    h, w = f.get("height"), f.get("width")
    if h and w:
        return min(h, w)
    return h


def video_label(f: dict) -> str:
    fid = str(f.get("format_id") or "")
    note = (f.get("format_note") or "").strip()
    h = quality_of(f)
    if fid == "download":
        return "NOWM"
    if fid == "hd":
        return "HD"
    if fid == "sd":
        return "SD"
    if h:
        return f"{h}p"
    if note and note.lower() not in ("dash video", "default"):
        return note
    return "ORIGINAL"


def is_progressive(f: dict) -> bool:
    v, a = f.get("vcodec"), f.get("acodec")
    if v and v != "none" and a and a != "none":
        return True
    # Facebook / Instagram progressive renditions report unknown codecs
    if v in (None, "none") and a in (None, "none"):
        return str(f.get("format_id")) in ("sd", "hd", "1", "2", "3", "download")
    return False


def build_options(info: dict, ttl: int = 6 * 3600, url: str = "") -> dict:
    formats = [f for f in (info.get("formats") or []) if f.get("url")]
    plat = platform_of(info)
    title = info.get("title") or info.get("description") or "video"
    uploader = info.get("uploader") or info.get("channel") or ""
    base_name = safe_name(f"{uploader} - {title}" if uploader else title)
    exp = int(time.time()) + ttl

    videos, audios = [], []
    for f in formats:
        proto = (f.get("protocol") or "https").split("+")[0]
        if proto not in ("https", "http", "m3u8", "m3u8_native", "dash"):
            continue
        v, a = f.get("vcodec"), f.get("acodec")
        if v == "none" and a not in (None, "none"):
            audios.append(f)
        elif is_progressive(f):
            videos.append(f)
        elif v not in (None, "none") and a in (None, "none"):
            videos.append(f)

    # audio candidates
    best_audio = None
    if audios:
        best_audio = max(audios, key=lambda f: (f.get("abr") or f.get("tbr") or 0))

    def size_of(f):
        return f.get("filesize") or f.get("filesize_approx")

    # resolve missing sizes
    todo = [f for f in videos + audios if not size_of(f)]
    futures = {
        id(f): _head_pool.submit(head_size, f["url"], f.get("http_headers"))
        for f in todo
    }
    for f in todo:
        try:
            f["_size"] = futures[id(f)].result(timeout=14)
        except Exception:
            f["_size"] = None

    def sz(f):
        return size_of(f) or f.get("_size")

    out_video, seen = [], set()
    for f in videos:
        u = f["url"]
        if u in seen:
            continue
        seen.add(u)
        prog = is_progressive(f)
        size = sz(f)
        audio_extra = None
        merged_ok = False
        if not prog and best_audio:
            a_size = sz(best_audio)
            audio_extra = {
                "u": best_audio["url"],
                "h": best_audio.get("http_headers") or {},
                "s": a_size,
            }
            merged_ok = bool(size and a_size and (size + a_size) <= MAX_MERGE_MB * 1024 * 1024)
        ext = f.get("ext") or "mp4"
        delivered = (size + audio_extra["s"]) if (merged_ok and audio_extra) else size
        item = {
            "kind": "video" if prog else "video_only",
            "label": video_label(f),
            "height": quality_of(f),
            "ext": ext,
            "size": delivered,
            "size_text": human_bytes(delivered),
            "video_only_size": size,
            "video_only_size_text": human_bytes(size),
            "mime": "video/mp4" if ext == "mp4" else f"video/{ext}",
            "merged": merged_ok,
            "merged_size": (size + audio_extra["s"]) if (merged_ok and audio_extra) else None,
        }
        item["merged_size_text"] = human_bytes(item["merged_size"])
        item["token"] = sign(
            {
                "u": u,
                "h": f.get("http_headers") or {},
                "a": audio_extra if merged_ok else None,
                "f": f"{base_name} [{item['label']}].{ext}",
                "m": item["mime"],
                "src": url,
                "fid": str(f.get("format_id") or ""),
                "e": exp,
            }
        )
        out_video.append(item)

    out_video.sort(key=lambda i: (0 if i["kind"] == "video" else 1, -(i["height"] or 0), -(i["size"] or 0)))
    seen_h, deduped = set(), []
    for i in out_video:
        key = (i["kind"], i["height"] or i["size"])
        if key in seen_h:
            continue
        seen_h.add(key)
        deduped.append(i)
    out_video = deduped
    out_audio = []
    if best_audio:
        a_ext = "m4a" if "mp4" in (best_audio.get("acodec") or "") else (best_audio.get("ext") or "m4a")
        a_size = sz(best_audio)
        out_audio.append(
            {
                "kind": "audio",
                "label": "AUDIO",
                "ext": a_ext,
                "size": a_size,
                "size_text": human_bytes(a_size),
                "mime": "audio/mp4" if a_ext in ("m4a", "mp4") else f"audio/{a_ext}",
                "token": sign(
                    {
                        "u": best_audio["url"],
                        "h": best_audio.get("http_headers") or {},
                        "f": f"{base_name}.{a_ext}",
                        "m": "audio/mp4" if a_ext in ("m4a", "mp4") else f"audio/{a_ext}",
                        "src": url,
                        "fid": str(best_audio.get("format_id") or ""),
                        "e": exp,
                    }
                ),
            }
        )

    dur = info.get("duration")
    return {
        "ok": True,
        "platform": plat,
        "title": title,
        "uploader": uploader,
        "thumbnail": info.get("thumbnail"),
        "duration": int(dur) if dur else None,
        "duration_text": (
            time.strftime("%H:%M:%S", time.gmtime(dur)) if dur and dur >= 3600
            else (time.strftime("%M:%S", time.gmtime(dur)) if dur else None)
        ),
        "video": out_video[:6],
        "audio": out_audio,
        "delivery": DELIVERY,
    }


# ---------------------------------------------------------------- routes
class ResolveBody(BaseModel):
    url: str


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(BASE_DIR, "static", "index.html"), encoding="utf-8") as fh:
        return HTMLResponse(fh.read())


STATIC_DIR = os.path.join(BASE_DIR, "static")


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.webmanifest"),
                        media_type="application/manifest+json",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sw.js")
def service_worker():
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"), media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/icons/{name}")
def icon(name: str):
    path = os.path.join(STATIC_DIR, "icons", os.path.basename(name))
    if not os.path.isfile(path):
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/favicon.svg")
def favicon():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           '<rect width="24" height="24" rx="6" fill="#3ee0a8"/>'
           '<path d="M12 5v9m0 0 4-4m-4 4-4-4M6 18h12" stroke="#04121a" stroke-width="2.2" '
           'stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>')
    return Response(svg, media_type="image/svg+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True, "delivery": DELIVERY, "impersonate": _has_cffi()}


@app.post("/api/resolve")
def resolve(body: ResolveBody):
    url = (body.url or "").strip()
    if not url.startswith("http"):
        return JSONResponse({"ok": False, "error": "bad_url"}, status_code=400)
    if not _probe_lock.acquire(timeout=45):
        return JSONResponse({"ok": False, "error": "busy"}, status_code=503)
    try:
        with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
            info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                return JSONResponse({"ok": False, "error": "no_media"}, status_code=422)
            info = entries[0]
        data = build_options(info, url=url)
        # Vercel free runtime has no ffmpeg: only direct, already-muxed streams
        data["video"] = [o for o in data.get("video") or [] if not o.get("merged")]
        if not data["video"] and not data["audio"]:
            return JSONResponse({"ok": False, "error": "no_media"}, status_code=422)
        return data
    except yt_dlp.utils.DownloadError as exc:
        msg = str(exc)
        code = "private" if "login" in msg.lower() or "private" in msg.lower() else "unavailable"
        return JSONResponse({"ok": False, "error": code, "detail": msg[:300]}, status_code=422)
    except Exception as exc:  # pragma: no cover
        return JSONResponse({"ok": False, "error": "failed", "detail": str(exc)[:300]}, status_code=500)
    finally:
        _probe_lock.release()


def _upstream(url: str, headers: dict, range_header: str | None = None) -> _Stream:
    hdrs = _merge_headers(headers, range_header)
    creq = _cffi()
    if creq is not None:
        r = creq.get(url, headers=hdrs, impersonate="chrome", stream=True,
                     timeout=30, allow_redirects=True)
        if r.status_code >= 400:
            r.close()
            raise urllib.error.HTTPError(url, r.status_code, "upstream", None, None)
        return _Stream(r, True)
    req = urllib.request.Request(url)
    for k, v in hdrs.items():
        req.add_header(k, v)
    return _Stream(urllib.request.urlopen(req, timeout=30), False)


def _disposition(name: str) -> str:
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "file"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(name)}"


def _ytdlp_fetch(src: str, fid: str, dest_dir: str) -> str:
    opts = dict(YDL_OPTS)
    opts.update({
        "format": fid or "best",
        "outtmpl": os.path.join(dest_dir, "media.%(ext)s"),
        "skip_download": False,
        "noprogress": True,
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([src])
    files = [f for f in os.listdir(dest_dir) if not f.endswith(".part")]
    if not files:
        raise RuntimeError("nothing downloaded")
    return os.path.join(dest_dir, files[0])


@app.get("/f/{token}")
def download(token: str, request: Request):
    try:
        p = unsign(token)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=410)

    if DELIVERY == "redirect" and not p.get("a"):
        return RedirectResponse(p["u"], status_code=302)

    if p.get("a"):
        return _merged(p, request)

    rng = request.headers.get("range")
    try:
        up = _upstream(p["u"], p.get("h"), rng)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 410) and p.get("src"):
            return _fallback(p)
        return JSONResponse({"ok": False, "error": "upstream", "status": exc.code}, status_code=502)
    except Exception as exc:
        if p.get("src"):
            return _fallback(p)
        return JSONResponse({"ok": False, "error": "upstream", "detail": str(exc)[:200]}, status_code=502)

    headers = {
        "Content-Disposition": _disposition(p.get("f") or "video.mp4"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for h in ("Content-Length", "Content-Range"):
        if up.headers.get(h):
            headers[h] = up.headers[h]
    return StreamingResponse(
        iter(lambda: up.read(262144), b""),
        status_code=up.status,
        media_type=p.get("m") or "application/octet-stream",
        headers=headers,
    )


def _fallback(p: dict):
    """CDN refused a bare request (TikTok/Akamai): let yt-dlp fetch it with its session."""
    tmpdir = tempfile.mkdtemp(prefix="nazzel-dl-")
    try:
        path = _ytdlp_fetch(p["src"], p.get("fid") or "", tmpdir)
        size = os.path.getsize(path)
        headers = {
            "Content-Disposition": _disposition(p.get("f") or "video.mp4"),
            "Content-Length": str(size),
            "Accept-Ranges": "none",
        }
        return FileResponse(path, media_type=p.get("m") or "application/octet-stream",
                            headers=headers, background=_cleanup(tmpdir))
    except Exception as exc:
        _cleanup(tmpdir)()
        return JSONResponse({"ok": False, "error": "fetch_failed", "detail": str(exc)[:200]},
                            status_code=502)


def _merged(p: dict, request: Request):
    """Mux a video-only DASH rendition with the best audio track (stream copy)."""
    if not shutil.which("ffmpeg"):
        return JSONResponse({"ok": False, "error": "ffmpeg_missing"}, status_code=500)
    tmpdir = tempfile.mkdtemp(prefix="nazzel-")
    vpath = os.path.join(tmpdir, "v.mp4")
    apath = os.path.join(tmpdir, "a.m4a")
    opath = os.path.join(tmpdir, "out.mp4")
    try:
        for src, dst in ((p["u"], vpath), (p["a"]["u"], apath)):
            with _upstream(src, p.get("h"), None) as up, open(dst, "wb") as fh:
                shutil.copyfileobj(up, fh, 262144)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", vpath, "-i", apath,
             "-c", "copy", "-movflags", "+faststart", opath],
            check=True, timeout=600,
        )
        size = os.path.getsize(opath)
        headers = {
            "Content-Disposition": _disposition(p.get("f") or "video.mp4"),
            "Content-Length": str(size),
            "Accept-Ranges": "none",
        }
        return FileResponse(opath, media_type="video/mp4", headers=headers,
                            background=_cleanup(tmpdir))
    except subprocess.CalledProcessError:
        _cleanup(tmpdir)()
        return JSONResponse({"ok": False, "error": "merge_failed"}, status_code=502)
    except Exception as exc:
        _cleanup(tmpdir)()
        return JSONResponse({"ok": False, "error": "upstream", "detail": str(exc)[:200]}, status_code=502)


def _cleanup(path: str):
    def run():
        shutil.rmtree(path, ignore_errors=True)
    return run


@app.get("/d")
def download_query(request: Request, t: str = ""):
    return download(t, request)
