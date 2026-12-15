import os, re, shutil, subprocess, glob, json, secrets, string, time, sqlite3, threading, functools, contextlib
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, RedirectResponse, JSONResponse
from pydantic import BaseModel, ValidationError

app = FastAPI(title="ClipKaro API")

# --- Rate limiting / request-size / security headers ---
# Buckets are per (client, class): heavy work, light POSTs, speed test, other GETs.
# NOTE: limits are per instance; the four Render instances each keep their own.
_buckets = {}; _lock = threading.Lock()
HEAVY = ("/shorts","/download","/batch","/edit","/merge","/bgmusic","/thumbnail","/info","/unshorten")
_LIMITS = {"heavy": 12, "light": 30, "speed": 6, "get": 600}
MAX_BODY = 65536

def _client_ip(request):
    # X-Forwarded-For is only trusted behind Render's proxy (RENDER env is set
    # there) or when explicitly enabled. The proxy *appends* the real client,
    # so the last entry is the trustworthy one; earlier entries are client-
    # supplied and spoofable. Direct/local traffic uses the socket peer.
    if os.environ.get("RENDER") or os.environ.get("CLIPKARO_TRUST_PROXY") == "1":
        xff = request.headers.get("x-forwarded-for") or ""
        parts = [x.strip() for x in xff.split(",") if x.strip()]
        if parts:
            return parts[-1][:64]
    return request.client.host if request.client else "?"

def _rate_class(request):
    path = request.url.path
    if request.method == "POST":
        tool_path = path[4:] if path.startswith("/job/") else path
        return "heavy" if tool_path.startswith(HEAVY) else "light"
    if path == "/speeddata":
        return "speed"
    return "get"

def _rate_ok(ip, cls, now=None):
    now = time.time() if now is None else now
    with _lock:
        if len(_buckets) > 10000:  # bound memory from one-off / spoofed IPs
            for k in [k for k, v in _buckets.items() if not v or now - v[-1] >= 60]:
                _buckets.pop(k, None)
        hits = [t for t in _buckets.get((ip, cls), []) if now - t < 60]
        if len(hits) >= _LIMITS[cls]:
            _buckets[(ip, cls)] = hits
            return False
        hits.append(now); _buckets[(ip, cls)] = hits
        return True

class _SecurityMiddleware:
    """Pure ASGI middleware: body-size cap on the actual stream (chunked
    bodies have no Content-Length; a bogus header must not 500), per-class
    rate limiting, and security headers on every response."""
    def __init__(self, app):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send); return
        request = Request(scope)
        async def send_with_headers(msg):
            if msg["type"] == "http.response.start":
                headers = list(msg.get("headers", []))
                present = {k.lower() for k, _ in headers}
                for k, v in ((b"x-content-type-options", b"nosniff"),
                             (b"x-frame-options", b"DENY"),
                             (b"referrer-policy", b"no-referrer"),
                             (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")):
                    if k not in present:
                        headers.append((k, v))
                msg = dict(msg); msg["headers"] = headers
            await send(msg)
        if request.method in ("POST", "PUT", "PATCH"):
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    too_big = int(declared) > MAX_BODY
                except ValueError:
                    await JSONResponse({"detail": "Galat request."}, status_code=400)(scope, receive, send_with_headers); return
                if too_big:
                    await JSONResponse({"detail": "Request bahut badi hai."}, status_code=413)(scope, receive, send_with_headers); return
            body = b""
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return
                body += msg.get("body", b"")
                if len(body) > MAX_BODY:
                    await JSONResponse({"detail": "Request bahut badi hai."}, status_code=413)(scope, receive, send_with_headers); return
                if not msg.get("more_body"):
                    break
            sent = False
            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()
            receive = replay
        if not _rate_ok(_client_ip(request), _rate_class(request)):
            await JSONResponse({"detail": "Bahut zyada request — 1 minute ruk kar phir try karo."},
                               status_code=429, headers={"Retry-After": "60"})(scope, receive, send_with_headers); return
        _cleanup_expired()
        await self.app(scope, receive, send_with_headers)

app.add_middleware(_SecurityMiddleware)

# CORS added last so it is outermost: 413/429 errors also carry CORS headers
# and the browser can read the error message.
app.add_middleware(CORSMiddleware, allow_origins=["https://clipkaro.pages.dev","http://localhost:8000","http://127.0.0.1:8000"], allow_methods=["GET","POST"], allow_headers=["Content-Type"])

@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    print("UNHANDLED:", type(exc).__name__, str(exc)[:300], flush=True)
    return JSONResponse({"detail": "Server par kuch gadbad hui — dobara try karo."}, status_code=500,
                        headers={"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"})

ROOT = os.environ.get("CLIPKARO_ROOT", "/tmp/clipkaro")
if os.path.islink(ROOT):
    raise RuntimeError("CLIPKARO_ROOT must not be a symlink")
os.makedirs(ROOT, mode=0o700, exist_ok=True)

# Structured diagnostics are emitted to Render logs and a bounded local snapshot.
import logging, hmac
_diag_logger = logging.getLogger("clipkaro.jobs")
if not _diag_logger.handlers:
    _diag_logger.setLevel(logging.INFO)
    _diag_logger.addHandler(logging.StreamHandler())
_DIAG_FILE = os.path.join(ROOT, "feature-events.jsonl")
def _diag_event(tool, stage, job_id=None, **fields):
    event = {"event":"clipkaro_job","tool":str(tool)[:40],"stage":str(stage)[:40],
             "job_id":job_id,"timestamp":int(time.time())}
    for key in ("duration_ms","error_category","status","files_count"):
        if key in fields: event[key] = fields[key]
    line = json.dumps(event, separators=(",", ":"))
    _diag_logger.info(line)
    try:
        with open(_DIAG_FILE, "a", encoding="utf-8") as fh: fh.write(line + "\n")
        if os.path.getsize(_DIAG_FILE) > 1_000_000:
            with open(_DIAG_FILE, "rb") as fh:
                fh.seek(-500_000, os.SEEK_END); tail = fh.read()
            with open(_DIAG_FILE, "wb") as fh: fh.write(tail)
    except OSError: pass

# --- Concurrency: at most 2 heavy jobs at once, however they arrive ---
# Direct POST endpoints and /job/* share this semaphore; previously direct
# endpoints bypassed it entirely and could spawn unbounded yt-dlp/ffmpeg.
_job_sem = threading.BoundedSemaphore(1)
_SLOT_TIMEOUT = 60
_created = threading.local()  # job dirs created by this thread (failure cleanup)

@contextlib.contextmanager
def _heavy_slot():
    if getattr(_created, "slot_held", False):
        yield; return
    if not _job_sem.acquire(timeout=_SLOT_TIMEOUT):
        raise HTTPException(503, "Server busy hai — thodi der baad try karo.")
    _created.slot_held = True
    _created.dirs = []
    try:
        yield
    except BaseException:
        for d in _created.dirs:
            shutil.rmtree(d, ignore_errors=True)
        raise
    finally:
        _created.slot_held = False
        _created.dirs = []
        _job_sem.release()

def _heavy(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        with _heavy_slot():
            return fn(*a, **k)
    return wrapper

def _make_job_dir():
    """128-bit unguessable job id = the capability token for /job and /file."""
    job = secrets.token_hex(16)
    d = os.path.join(ROOT, job)
    os.makedirs(d, mode=0o700, exist_ok=False)
    dirs = getattr(_created, "dirs", None)
    if dirs is not None:
        dirs.append(d)
    return job, d

_JOB_ID_RE = r"[a-f0-9]{32}"

class ShortsReq(BaseModel):
    url: str; start: str | None = None; end: str | None = None; part: int = 180; quality: int = 1080
class DlReq(BaseModel):
    url: str; type: str = "video"; quality: int = 1080; bitrate: int = 320; playlist: bool = False
class BatchReq(BaseModel):
    urls: list[str]; type: str = "video"; quality: int = 1080; bitrate: int = 320
class EditReq(BaseModel):
    url: str; action: str; speed: float = 2.0; start: str | None = None; end: str | None = None
class MergeReq(BaseModel):
    url1: str; url2: str
class BgReq(BaseModel):
    url: str; music_url: str; volume: float = 0.3
class UrlReq(BaseModel):
    url: str

def secs(t):
    if t is None or t == "": return None
    try:
        parts = t.strip().split(":")
        if not 1 <= len(parts) <= 3 or any(not re.fullmatch(r"\d+(?:\.\d+)?", x) for x in parts):
            raise ValueError
        values = [float(x) for x in parts]
        value = sum(v * 60 ** i for i, v in enumerate(reversed(values)))
        if not __import__("math").isfinite(value) or value < 0:
            raise ValueError
        return value
    except (TypeError, ValueError):
        raise HTTPException(400, "Time sahi format mein daalo (jaise 1:25 ya 00:01:25).")

def clean_url(url):
    # YouTube share params (?is=, ?si=, feature=) hatao — kabhi extractor atakta hai
    from urllib.parse import urlparse, parse_qs, urlencode
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    if host == "youtube.com" or host.endswith(".youtube.com") or host in ("youtu.be", "www.youtu.be"):
        keep = {k: v for k, v in parse_qs(p.query).items() if k in ("v", "list", "t")}
        return p._replace(query=urlencode(keep, doseq=True)).geturl()
    return url.strip()

def guard_url(url):
    from urllib.parse import urlparse as _u
    url = (url or "").strip()
    if len(url) > 2048 or not re.match(r"https?://", url, re.I):
        raise HTTPException(400, "Sahi link daalo (http/https).")
    if any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise HTTPException(400, "Sahi link daalo (http/https).")
    pp = _u(url)
    if pp.username or pp.password: raise HTTPException(400, "Password wala link nahi chalega.")
    if not _public_host(url): raise HTTPException(400, "Private/local address wala link nahi chalega.")
    return url
_POT = ["--extractor-args", "youtubepot-bgutilscript:server_home=/opt/bgutil/server"]
def _yt_args(client, proxy=False):
    a = ["-4", "--js-runtimes", "deno", "--extractor-args", f"youtube:player_client={client}"] + _POT
    return (["--proxy", "socks5://127.0.0.1:1080"] + a) if proxy else a
YT_ATTEMPTS = [_yt_args("mweb", proxy=True), _yt_args("mweb")]
YT_ARGS = YT_ATTEMPTS[0]
YT_FALLBACK = YT_ATTEMPTS[1]

_prog = threading.local()
def _set_prog(pct, stage):
    cb = getattr(_prog, "cb", None)
    if cb:
        try: cb(max(0, min(99, int(pct))), stage)
        except Exception: pass

def run(cmd, timeout=600):
    # Stream output taaki real % progress mile (yt-dlp download %, ffmpeg time)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
    lines = []; _stored = 0
    import signal as _sig2
    timed_out = threading.Event()
    def _kill_on_deadline():
        if proc.poll() is None:
            timed_out.set()
            try: os.killpg(proc.pid, _sig2.SIGKILL)
            except Exception:
                try: proc.kill()
                except Exception: pass
    _timer = threading.Timer(timeout, _kill_on_deadline)
    _timer.daemon=True; _timer.start()
    try:
        for line in proc.stdout:
            lines.append(line); _stored += len(line)
            if _stored > 5_000_000:  # keep memory bounded; tail has the error
                del lines[:len(lines) // 2]
                _stored = sum(len(x) for x in lines)
            m = re.search(r"\[download\]\s+([\d.]+)%", line)
            if m: _set_prog(float(m.group(1)) * 0.8, "Download ho raha hai")
            elif "time=" in line and getattr(_prog, "duration", None):
                t = re.search(r"time=(\d+):(\d+):([\d.]+)", line)
                if t:
                    cur = int(t.group(1))*3600 + int(t.group(2))*60 + float(t.group(3))
                    _set_prog(80 + 19 * min(cur / _prog.duration, 1), "Video ban raha hai")
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        _kill_on_deadline()
        proc.wait(timeout=5)
    finally:
        _timer.cancel()
    if timed_out.is_set():
        raise HTTPException(504, "Kaam mein bahut time laga — chhota link/part try karo.")
    class R: pass
    r = R(); r.returncode = proc.returncode; r.stdout = "".join(lines); r.stderr = ""
    if r.returncode:
        err = (r.stderr or r.stdout or "").strip().splitlines()
        _errlines = [l for l in err if "ERROR" in l or "Sign in" in l]
        last = (_errlines[-1] if _errlines else (err[-1] if err else ""))[:300]
        print("CMD FAIL:", cmd[0], last, flush=True)
        if "Sign in to confirm" in last or "not a bot" in last:
            raise HTTPException(502, f"YouTube ne server ko bot samajh kar roka — thodi der baad phir try karo, ya chat mein link bhejo. [{last[:160]}]")
        if "Private video" in last or "login" in last.lower():
            raise HTTPException(400, "Ye private/login wali video hai — nahi chalegi.")
        raise HTTPException(400, f"Video nahi mili — link check karo. ({last})" if last else "Video nahi mili — link check karo.")
    return r

def ytdlp(url, d, extra, playlist=False):
    url = clean_url(guard_url(url))
    # NOTE: yt-dlp/extractor redirects and media CDNs cannot be IP-pinned the
    # way _safe_http_get pins our own fetches; the entry URL is validated by
    # guard_url and downloads are size/time capped as mitigation.
    base = ["yt-dlp", "--newline", "-N", "8", "--http-chunk-size", "10M", "--retries", "10",
            "--fragment-retries", "10", "--socket-timeout", "30",
            "--max-filesize", os.environ.get("CLIPKARO_MAX_FILESIZE", "1024M")] + ([] if playlist else ["--no-playlist"]) + extra
    attempts = YT_ATTEMPTS if ("youtube" in url or "youtu.be" in url) else [YT_ARGS]
    last = None
    for args in attempts:
        try:
            return run(base + args + [url])
        except HTTPException as e:
            last = e
            for p in glob.glob(d + "/*"): os.remove(p)
    raise last

def yt_id(url):
    from urllib.parse import urlparse as _u, parse_qs as _pq
    try:
        p = _u(url); host = (p.hostname or "").lower()
    except Exception:
        return None
    vid = None
    if host in ("youtu.be", "www.youtu.be"):
        vid = p.path.lstrip("/").split("/")[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        m = re.match(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", p.path)
        vid = m.group(1) if m else (_pq(p.query).get("v") or [None])[0]
    return vid if vid and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None

def _pick_invidious_video(fmts, height, section=None):
    """Highest mp4 at/under height, preferring avc1 (fast decode/copy on the
    free CPU) over av01. Without a section the whole file is downloaded, so
    only formats that fit the download cap are eligible — picking a 1.7GB
    1080p60 file for a long video used to fail instantly with 'file too big'
    and surface as a generic bot-wall error."""
    def hgt(f):
        m = re.match(r"(\d+)p", f.get("qualityLabel") or "")
        return int(m.group(1)) if m else 0
    videos = [f for f in fmts if (f.get("type") or "").startswith("video/mp4")
              and f.get("url") and 0 < hgt(f) <= height]
    if not section:
        videos = [f for f in videos
                  if int(f.get("clen") or f.get("contentLength") or 0) <= 1_024_000_000]
    if not videos: return None
    return max(videos, key=lambda f: (hgt(f), "avc1" in (f.get("type") or ""),
                                       -int(f.get("bitrate") or 0)))

def _proxy_fetch_bytes(url, timeout=30, max_bytes=2_000_000):
    """Fetch via local WARP SOCKS proxy (curl). Only for fixed/validated
    https hosts (Invidious instances): direct egress to the one working
    instance is 'Network is unreachable' from Render, WARP egress may not be."""
    if not url.startswith("https://") or not _public_host(url):
        raise OSError("proxy fetch host rejected")
    # HTTP proxy first: ffmpeg section download uses the same HTTP proxy, so
    # the stream URL is issued to the same egress IP ffmpeg will use.
    # (SOCKS egress is IPv6, HTTP egress IPv4 — mixing them gave 403.)
    last = ""
    for proxy in ("socks5h://127.0.0.1:1080", "http://127.0.0.1:8080"):
        r = subprocess.run(["curl", "-sS", "--fail", "--proxy", proxy,
                            "--max-time", str(timeout), "--max-filesize", str(max_bytes),
                            "-A", "Mozilla/5.0", url],
                           capture_output=True, timeout=timeout + 10)
        if not r.returncode:
            return r.stdout[:max_bytes]
        last = f"proxy curl {r.returncode}: {r.stderr.decode('utf-8','ignore')[:120]}"
    raise OSError(last)

def _proxy_range(url, a, b, dest_fh):
    """Byte-range download of a signed googlevideo stream via the Cloudflare
    edge proxy (functions/api/ytstream.js): Render and WARP egress IPs both
    get 403 from googlevideo, edge egress does not."""
    host = (urlparse(url).hostname or "").lower()
    if not host.endswith(".googlevideo.com"):
        raise OSError(f"unexpected stream host {host}")
    body = json.dumps({"url": url}).encode()
    r = subprocess.run(["curl", "-sS", "--fail", "--max-time", "300",
                        "-X", "POST", "https://clipkaro.pages.dev/api/ytstream",
                        "-H", "Content-Type: application/json",
                        "-H", f"Range: bytes={a}-{b}",
                        "--data-binary", "@-"],
                       input=body, stdout=dest_fh, stderr=subprocess.PIPE, timeout=320)
    dest_fh.flush()
    if r.returncode:
        raise OSError(f"edge range curl {r.returncode}: {r.stderr.decode('utf-8','ignore')[:120]}")
    if os.fstat(dest_fh.fileno()).st_size == 0:
        raise OSError(f"edge range empty {a}-{b}")

def _edge_download(fmt, path, max_bytes):
    """Full stream download in 8MB edge-proxy ranges (googlevideo 403s
    direct Render/WARP egress)."""
    total = int(fmt.get("clen") or fmt.get("contentLength") or 0)
    if total and total > max_bytes:
        raise OSError("file too big")
    done = 0
    with open(path, "wb") as fh:
        while True:
            end = done + 8_000_000 - 1
            if total: end = min(end, total - 1)
            before = fh.tell()
            _proxy_range(fmt["url"], done, end, fh)
            got = fh.tell() - before
            done += got
            if total:
                _set_prog(10 + 60 * done / total, "Download ho raha hai")
                if done >= total: break
            if got < 8_000_000: break
            if done > max_bytes: raise OSError("file too big")
    return path

def _invidious_section_file(fmt, section, path):
    """Download only the DASH segments covering section (init + moof/mdat
    segments located via the sidx box) through the WARP proxy — the stream
    URL is bound to that egress IP, and ffmpeg cannot speak SOCKS."""
    import struct as _struct
    s, e = section
    head_path = path + ".head"
    with open(head_path, "wb") as fh:
        _proxy_range(fmt["url"], 0, 299999, fh)
    head = open(head_path, "rb").read(); os.remove(head_path)
    off = 0; init_end = None; segs = []
    while off + 8 <= len(head):
        size, typ = _struct.unpack(">I4s", head[off:off+8]); typ = typ.decode()
        if typ == "sidx":
            if head[off+8] != 0: raise OSError("sidx version unsupported")
            timescale = _struct.unpack(">I", head[off+16:off+20])[0]
            first_off = _struct.unpack(">I", head[off+24:off+28])[0]
            refcount = _struct.unpack(">H", head[off+30:off+32])[0]
            init_end = off + size + first_off
            p = off + 32; t = 0; byte = init_end
            for _ in range(refcount):
                refsize, subdur = _struct.unpack(">II", head[p:p+8]); p += 12
                refsize &= 0x7fffffff
                if t / timescale < e and (t + subdur) / timescale > s:
                    segs.append((byte, byte + refsize - 1, t / timescale))
                t += subdur; byte += refsize
            break
        if size == 0: break
        off += size
    if not segs or init_end is None:
        raise OSError(f"no DASH segments head={len(head)} first={head[4:8]!r} init={init_end}")
    with open(path, "wb") as fh:
        _proxy_range(fmt["url"], 0, init_end - 1, fh)
        for a, b, _t in segs:
            _proxy_range(fmt["url"], a, b, fh)
    return segs[0][2]

def invidious_fetch(url, d, height=1080, name="source", audio_only=False, section=None):
    """YouTube bot-wall fallback: Invidious instance se stream lekar download.
    Instance list, API replies and stream URLs are all third-party controlled,
    so every fetch goes through the pinned, redirect-validating safe fetcher
    with size caps (no curl -L to wherever it is told)."""
    vid = yt_id(url)
    if not vid: raise HTTPException(502, "YouTube ne server ko roka — chat mein link bhejo.")
    instances = ["https://yt.chocolatemoo53.com"]
    try:
        data = json.loads(_safe_fetch_bytes(
            "https://api.invidious.io/instances.json", timeout=15, max_bytes=2_000_000))
        instances += [x[1]["uri"] for x in data
                      if isinstance(x, list) and len(x) > 1 and isinstance(x[1], dict)
                      and x[1].get("type") == "https" and x[1].get("api")
                      and isinstance(x[1].get("uri"), str)]
    except Exception: pass
    errs = []
    for inst in dict.fromkeys(instances[:12]):
        try:
            api_url = f"{inst.rstrip('/')}/api/v1/videos/{vid}?fields=title,adaptiveFormats"
            try:
                raw = _safe_fetch_bytes(api_url, timeout=30, max_bytes=2_000_000)
            except Exception:
                raw = _proxy_fetch_bytes(api_url)
            info = json.loads(raw)
            fmts = info.get("adaptiveFormats") or []
            audios = [f for f in fmts if (f.get("type") or "").startswith("audio/mp4") and f.get("url")]
            audio = max(audios, key=lambda f: int(f.get("bitrate") or 0), default=None)
            if not audio: errs.append(f"{_host(inst)} no-audio fmts={len(fmts)}"); continue
            if audio_only:
                tmp = os.path.join(d, "tmp-audio.m4a")
                _edge_download(audio, tmp, 512_000_000)
                out = os.path.join(d, "out-audio.mp3")
                run(["ffmpeg", "-y", "-i", tmp, "-c:a", "libmp3lame", "-q:a", "0", out])
                os.remove(tmp)
                return out
            video = _pick_invidious_video(fmts, height, section)
            if not video: errs.append(f"{_host(inst)} no-video fmts={len(fmts)}"); continue
            print(f"Invidious fallback {inst} {video.get('qualityLabel')} section={section}", flush=True)
            out = os.path.join(d, name + ".mp4")
            if section:
                # Only the requested seconds: ffmpeg input-seeking issues HTTP
                # range requests against googlevideo, so a 25s clip from a
                # 42-min video moves ~19MB instead of the full 1.7GB file.
                # Stream URLs are third-party controlled: only allow the
                # googlevideo CDN host ffmpeg will talk to directly.
                for f in (video, audio):
                    host = (urlparse(f["url"]).hostname or "").lower()
                    if not host.endswith(".googlevideo.com"):
                        raise OSError(f"unexpected stream host {host}")
                s, e = section
                _set_prog(10, "Clip ka hissa download ho raha hai")
                vp, ap = os.path.join(d, "tmp-v.mp4"), os.path.join(d, "tmp-a.m4a")
                tv = _invidious_section_file(video, section, vp)
                ta = _invidious_section_file(audio, section, ap)
                run(["ffmpeg", "-y", "-ss", str(max(0, s - tv)), "-i", vp,
                     "-ss", str(max(0, s - ta)), "-i", ap, "-t", str(e - s),
                     "-c", "copy", "-movflags", "+faststart", out], timeout=300)
                os.remove(vp); os.remove(ap)
            else:
                vp, ap = os.path.join(d, "tmp-v.mp4"), os.path.join(d, "tmp-a.m4a")
                _edge_download(video, vp, 1_024_000_000)
                _edge_download(audio, ap, 512_000_000)
                run(["ffmpeg", "-y", "-i", vp, "-i", ap, "-c", "copy", "-movflags", "+faststart", out])
                os.remove(vp); os.remove(ap)
            if os.path.getsize(out) > 10000: return out
        except Exception as e:
            last = f"{_host(inst)} {type(e).__name__}: {getattr(e, 'detail', e)}"[:160]
            errs.append(last)
            print("Invidious fail", inst, last, flush=True)
    raise HTTPException(502, "YouTube ne server ko bot samajh kar roka — thodi der baad try karo, ya chat mein link bhejo. "
                             f"[fallback: {chr(59).join(errs)[:300]}]")

def fetch(url, d, height=1080, name="source", section=None):
    height = min(max(int(height or 1080), 144), 2160)
    extra = ["-f", f"bv*[height<={height}]+ba/b[height<={height}]/b", "--merge-output-format", "mp4",
             "-o", os.path.join(d, name + ".%(ext)s")]
    if section:
        # Download only the requested seconds, not the whole (possibly
        # hour-long) source — full download blew the size cap / free CPU.
        extra += ["--download-sections", f"*{section[0]}-{section[1]}",
                  "--force-keyframes-at-cuts"]
    try:
        ytdlp(url, d, extra)
    except HTTPException:
        if yt_id(url): return invidious_fetch(url, d, height, name, section=section)
        raise
    v = [p for p in glob.glob(d + "/" + name + ".*") if not p.endswith((".part",))]
    if not v: raise HTTPException(400, "Video download nahi hui.")
    return v[0]

def listing(d, job):
    from urllib.parse import quote
    try:
        from .storage import is_configured, upload_and_sign
    except ImportError:
        from storage import is_configured, upload_and_sign
    base = os.path.realpath(d); files = []
    for p in sorted(glob.glob(d + "/**/out*", recursive=True)):
        rp = os.path.realpath(p)
        if os.path.commonpath([base, rp]) != base or not os.path.isfile(rp): continue
        if not os.path.basename(p).startswith("out-"): continue
        name = os.path.basename(p); size = os.path.getsize(rp)
        if size <= 0: raise HTTPException(500, "Output file khali hai — dobara try karo.")
        if is_configured():
            try: url = upload_and_sign(rp, job, name); storage = "r2"
            except Exception as exc:
                _diag_event("storage", "FAILED", job, error_category="r2_upload")
                print("R2 upload failed:", type(exc).__name__, flush=True)
                raise HTTPException(503, "File storage abhi available nahi — thodi der baad try karo.")
        else:
            url = f"/file/{job}/" + quote(os.path.relpath(p, d)); storage = "local"
        files.append({"name":name,"size_mb":round(size/1e6,2),"url":url,"storage":storage})
    return {"files":files,"storage":"r2" if is_configured() else "local"}

_health_cache = None
@app.get("/health")
def health():
    global _health_cache
    if _health_cache is None:
        def ver(c):
            try: return subprocess.run(c, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
            except Exception: return None
        _health_cache = {"ok": True, "version": "section23-edge-full", "yt_dlp": ver(["yt-dlp", "--version"]),
                         "deno": ver(["deno", "--version"]),
                         "node": ver(["node", "--version"]),
                         "pot": (lambda r: ((getattr(r,"stdout","") or "") + (getattr(r,"stderr","") or "")).strip()[:200])(subprocess.run(["node", "/opt/bgutil/server/build/generate_once.js", "--version"], capture_output=True, text=True, timeout=20))}
    return _health_cache

@app.get("/admin/diagnostics")
def admin_diagnostics(request: Request):
    token=os.environ.get("CLIPKARO_ADMIN_TOKEN","")
    auth=request.headers.get("authorization","")
    if not token or not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:],token):
        raise HTTPException(401,"Admin authentication required.")
    counts={}; recent=[]
    try:
        with open(_DIAG_FILE,"r",encoding="utf-8") as fh:
            for line in fh.readlines()[-500:]:
                try:
                    ev=json.loads(line); recent.append(ev); tool=ev.get("tool","unknown")
                    counts.setdefault(tool,{"events":0,"failed":0,"completed":0})
                    counts[tool]["events"]+=1
                    counts[tool]["failed"]+=int(ev.get("stage")=="FAILED")
                    counts[tool]["completed"]+=int(ev.get("stage")=="COMPLETED")
                except Exception: continue
    except OSError: pass
    try:
        from .storage import is_configured
    except ImportError:
        from storage import is_configured
    return {"storage":"r2" if is_configured() else "local_fallback","r2_configured":is_configured(),
            "tools":counts,"recent_events":recent[-100:],
            "note":"Recent process-local diagnostic events; not a durable historical ledger."}

def _source_duration(url):
    """Read duration before section download; None means metadata unavailable."""
    clean = clean_url(guard_url(url))
    vid = yt_id(clean)
    if vid:
        try:
            api_url = f"https://yt.chocolatemoo53.com/api/v1/videos/{vid}?fields=lengthSeconds"
            try: raw = _safe_fetch_bytes(api_url, timeout=20, max_bytes=100_000)
            except Exception: raw = _proxy_fetch_bytes(api_url, timeout=20, max_bytes=100_000)
            dur = json.loads(raw).get("lengthSeconds")
            if isinstance(dur, (int, float)) and dur > 0: return float(dur)
        except Exception:
            pass
    for args in (YT_ARGS, YT_FALLBACK):
        try:
            raw = run(["yt-dlp","-J","--no-warnings","--no-playlist"] + args + [clean], timeout=90).stdout
            duration = json.loads(raw).get("duration")
            if isinstance(duration,(int,float)) and duration > 0: return float(duration)
        except Exception: continue
    return None

@app.post("/shorts")
@_heavy
def shorts(req: ShortsReq):
    guard_url(req.url)
    job, d = _make_job_dir()
    req.part = min(max(req.part, 10), 180)  # YouTube Shorts max 3 min
    s_req, e_req = secs(req.start), secs(req.end)
    if s_req is not None and e_req is not None and e_req <= s_req:
        raise HTTPException(400, "End time start se bada rakho.")
    if s_req is not None and e_req is not None and e_req-s_req > 180:
        raise HTTPException(400, "Shorts clip zyada se zyada 3 minute (180s) ki hogi.")
    source_duration = _source_duration(req.url) if (s_req is not None or e_req is not None) else None
    if source_duration is not None:
        if s_req is not None and s_req >= source_duration:
            raise HTTPException(400, "Start time video ki length se bahar hai.")
        if e_req is not None: e_req = min(e_req, source_duration)
        if s_req is not None and e_req is None: e_req = min(s_req+180, source_duration)
    if s_req is not None and e_req is not None:
        if e_req <= s_req: raise HTTPException(400, "Selected clip duration zero hai.")
        section=(s_req,e_req)
    elif s_req is not None:
        section=(s_req,min(s_req+180,source_duration) if source_duration else s_req+180)
    elif e_req is not None:
        if e_req > 180: raise HTTPException(400, "Shorts clip zyada se zyada 3 minute (180s) ki hogi.")
        section=(0,e_req)
    else: section=None
    src = fetch(req.url, d, req.quality, section=section)
    dur = float(run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "csv=p=0", src]).stdout.strip() or 0)
    if section:
        # Source file already starts at section[0]; spans are relative to it.
        if dur < 1: raise HTTPException(400, "Start time video ki length se bahar hai.")
        spans = [(0, min(section[1] - section[0], dur))]
    else:
        s, e = 0, dur
        spans = [(s + i * req.part, min(s + (i + 1) * req.part, e))
                 for i in range(int((e - s + req.part - 1) // req.part))][:10]
    _prog.duration = sum(b - a for a, b in spans)
    vf = ("fps=30,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1")
    for i, (a, b) in enumerate(spans, 1):
        run(["ffmpeg", "-y", "-ss", str(a), "-to", str(b), "-i", src, "-vf", vf,
             "-c:v", "libx264", "-crf", "24", "-preset", "ultrafast", "-threads", "1", "-maxrate", "4M",
             "-bufsize", "8M", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
             os.path.join(d, f"out-clip{i:02d}.mp4")])
    os.remove(src)
    return listing(d, job)

@app.post("/download")
@_heavy
def download(req: DlReq):
    guard_url(req.url)
    job, d = _make_job_dir()
    if req.type == "audio":
        br = min(max(int(req.bitrate or 320), 64), 320)
        try:
            ytdlp(req.url, d, ["-x", "--audio-format", "mp3", "--audio-quality", f"{br}K",
                               "-o", os.path.join(d, "out-%(title).60s.%(ext)s")], playlist=req.playlist)
        except HTTPException:
            if not yt_id(req.url) or req.playlist: raise
            invidious_fetch(req.url, d, audio_only=True)
    elif req.playlist:
        h = min(max(int(req.quality or 1080), 144), 2160)
        ytdlp(req.url, d, ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4",
                           "--playlist-end", "10", "-o", os.path.join(d, "out-%(playlist_index)02d-%(title).50s.%(ext)s")], playlist=True)
    else:
        src = fetch(req.url, d, req.quality)
        shutil.move(src, os.path.join(d, "out-video" + os.path.splitext(src)[1]))
    return listing(d, job)

_FILE_EXTS = {".mp4", ".mp3", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".webm", ".m4a", ".mov", ".mkv"}
@app.get("/file/{job}/{name:path}")
def file(job: str, name: str):
    if not re.fullmatch(_JOB_ID_RE, job):
        raise HTTPException(404, "File nahi mila.")
    parts = name.split("/")
    if (not name or "\\" in name or len(parts) > 3
            or any(part in ("", ".", "..") for part in parts)
            or not parts[-1].startswith("out-")
            or os.path.splitext(parts[-1])[1].lower() not in _FILE_EXTS):
        raise HTTPException(404, "File nahi mila.")
    base = os.path.realpath(os.path.join(ROOT, job))
    p = os.path.realpath(os.path.join(base, name))
    if os.path.commonpath([base, p]) != base or not os.path.isfile(p):
        raise HTTPException(404, "File nahi mila.")
    safe_name = re.sub(r'[^\w.\- ]', "_", os.path.basename(name)) or "download"
    return FileResponse(p, filename=safe_name,
                        headers={"Cache-Control": "private, no-store", "Accept-Ranges": "bytes"})


# --- Link unshortener: follows ad-redirect loops server-side ---
import base64, html as _html, ipaddress, socket
from urllib.parse import urlparse, urljoin, parse_qs, unquote
SHORTENERS = {"bit.ly","tinyurl.com","t.co","goo.gl","ow.ly","is.gd","buff.ly","cutt.ly","rebrand.ly","shorturl.at","rb.gy","tiny.cc","s.id","bl.ink","lnkd.in","youtu.be","fb.watch","amzn.to","geni.us"}
# Ad / paid-link / tracker gateways: user ko fake ad page dikha kar ghumate hain
AD_HOSTS = {"linkvertise.com","link-to.net","direct-link.net","adf.ly","ouo.io","ouo.press","sh.st","bc.vc","exe.io","gplinks.co","gplinks.in","droplink.co","link1s.com","shrinkearn.com","adlinkfly.com","short.am","za.gl","fc.lc","adshort.co","shrinkme.io","shrinkme.ink","shortly.xyz","clk.sh","zagl.io","earn4link.in","rocklinks.net","tnshort.net","mdiskshortner.link","short2url.in","urlshortx.com","paisalive.com","linkbnao.com","shortingly.me","viplinks.in","du-link.in","megaurl.in","getlink.in","indianshortner.com","adlink.click","linkrex.net","shorte.st","moourl.com","tny.im","ity.im","q.gs","j.gs","adcrun.ch","shrinkto.click","clickscoin.com","linkpoi.in","arolinks.com","tnlink.in","vearnl.com","pglink.in","shorten.ink","oko.sh","ay.link","sub2unlock.com","loot-link.com","lootlink.org","mboost.me","social-unlock.com","work.ink","bstlar.com","cety.app","boost.ink","rekonise.com","letsboost.net"}
AD_SUFFIXES = (".linkvertise.com",)
TRACK_PARAMS = {"utm_source","utm_medium","utm_campaign","utm_term","utm_content","fbclid","gclid","dclid","msclkid","mc_cid","mc_eid","igshid","ref_src","_ga","yclid","twclid","s_kwcid","vero_id","wickedid","oly_enc_id","oly_anon_id","rb_clickid","s_cid","mkt_tok"}
UNWRAP_PARAMS = ("url","u","target","dest","destination","redirect","redirect_url","redirecturl","to","link","out","go","r","q","href","next","return","returnurl","continue")
class UnshortenReq(BaseModel):
    url: str
def _host(u): return (urlparse(u).hostname or "").lower()
def _kind(u):
    h=_host(u)
    if h in AD_HOSTS or h.endswith(AD_SUFFIXES): return "ad"
    if h in SHORTENERS: return "shortener"
    return "site"
def _ip_is_public(ip):
    # Unwrap transition/mapped forms so e.g. ::ffff:127.0.0.1 or 6to4/Teredo
    # embedding a private IPv4 cannot slip through as "global" IPv6.
    for embedded in (getattr(ip, "ipv4_mapped", None), getattr(ip, "sixtofour", None)):
        if embedded is not None:
            ip = embedded
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and not _ip_is_public(teredo[0]):
        return False
    return bool(ip.is_global and not (ip.is_loopback or ip.is_link_local or ip.is_multicast
                                       or ip.is_private or ip.is_reserved or ip.is_unspecified))

def _resolve_public(u):
    """Validate a URL and resolve its host. Returns (parsed, host_ascii, [ips])
    only if *every* resolved address is public, else None. Callers that fetch
    must connect to one of these IPs (see _safe_http_get) so DNS cannot be
    rebound to a private address between check and connect."""
    try:
        parsed = urlparse(u)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        port = parsed.port
        if port is not None and port not in (80, 443):
            return None
        h = parsed.hostname.rstrip(".").lower()
        if not h or "%" in h or "_" in h:
            return None
        if h == "localhost" or h.endswith((".localhost", ".local", ".internal", ".home", ".lan")):
            return None
        try:
            addresses = [ipaddress.ip_address(h)]
            host_ascii = h
        except ValueError:
            # Alternate IPv4 spellings (2130706433, 0x7f000001, 0177.0.0.1,
            # 127.1) are parsed as loopback by resolvers/curl/yt-dlp but are
            # not valid ip_address() input: reject numeric-looking hosts.
            if all(re.fullmatch(r"0x[0-9a-f]+|[0-9]+", label) for label in h.split(".")):
                return None
            host_ascii = h.encode("idna").decode("ascii")
            infos = socket.getaddrinfo(host_ascii, None, type=socket.SOCK_STREAM)
            try:  # some resolvers return only AAAA; Render egress is IPv4-only
                infos += socket.getaddrinfo(host_ascii, None, socket.AF_INET,
                                             socket.SOCK_STREAM)
            except OSError:
                pass
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        if not addresses or not all(_ip_is_public(ip) for ip in addresses):
            return None
        # De-duplicate; IPv4 first — Render has no IPv6 egress, and trying
        # AAAA records first gave 'Network is unreachable' (Invidious fallback
        # died before it started). yt-dlp already forces -4 for same reason.
        uniq = list(dict.fromkeys(addresses))
        uniq.sort(key=lambda ip: ip.version != 4)
        return parsed, host_ascii, uniq
    except (ValueError, UnicodeError, OSError):
        return None

def _public_host(u):
    """Reject local, reserved and non-web destinations before server-side requests."""
    return _resolve_public(u) is not None

def _safe_http_get(url, timeout=12, max_bytes=262144, stream_to=None, deadline_s=None):
    """One HTTP(S) GET, pinned to a validated public IP (DNS-rebinding proof),
    TLS verified against the real hostname, no redirect following, body capped.
    Returns (status, headers_lowercase_dict, body_bytes_or_bytes_written)."""
    import http.client, ssl
    resolved = _resolve_public(url)
    if resolved is None:
        raise HTTPException(400, "Private/local address wala link nahi chalega.")
    parsed, host_ascii, addresses = resolved
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    last_err = None
    for ip in addresses[:8]:
        conn = None
        try:
            raw = socket.create_connection((str(ip), port), timeout=timeout)
            if parsed.scheme == "https":
                raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host_ascii)
            conn = http.client.HTTPConnection(host_ascii, port, timeout=timeout)
            conn.sock = raw
            host_hdr = f"[{host_ascii}]" if ":" in host_ascii else host_ascii
            conn.request("GET", path, headers={
                "Host": host_hdr,
                "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
                "Accept": "text/html,application/json,*/*",
                "Accept-Encoding": "identity",
                "Connection": "close"})
            resp = conn.getresponse()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            declared = headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise HTTPException(400, "File bahut badi hai.")
            # Stream chunk-by-chunk with an overall deadline so a trickling
            # server cannot hold the thread indefinitely. Redirect/error
            # bodies are never written to the destination file.
            started = time.time(); chunks = []; total = 0
            if deadline_s is None: deadline_s = 600 if stream_to else max(30, timeout * 3)
            fh = open(stream_to, "wb") if (stream_to is not None and resp.status == 200) else None
            try:
                while True:
                    if time.time() - started > deadline_s:
                        raise HTTPException(504, "Download mein bahut time laga.")
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    total += len(chunk)
                    if fh is not None:
                        if total > max_bytes:
                            raise HTTPException(400, "File bahut badi hai.")
                        fh.write(chunk)
                    elif stream_to is None:
                        if total > max_bytes:
                            chunks.append(chunk[:max_bytes - (total - len(chunk))])
                            break
                        chunks.append(chunk)
                    elif total > 262144:
                        break  # redirect/error body: discard, capped
            finally:
                if fh is not None:
                    fh.close()
            if stream_to is not None:
                return resp.status, headers, total if resp.status == 200 else 0
            return resp.status, headers, b"".join(chunks)
        except HTTPException:
            raise
        except Exception as e:  # try the next validated address
            last_err = e
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
    raise OSError(f"connect failed: {last_err}")

def _safe_fetch(url, timeout=12, max_bytes=262144, stream_to=None, max_redirects=5):
    """Follow redirects with _safe_http_get, re-validating + re-pinning every
    hop so a public URL cannot redirect the server into a private address.
    Returns (status, headers, body). When stream_to is set, a redirect hop's
    body is discarded and only the final response is written to disk."""
    cur = url
    for _ in range(max_redirects + 1):
        if not _public_host(cur):
            raise HTTPException(400, "Private/local address wala link nahi chalega.")
        status, headers, body = _safe_http_get(cur, timeout=timeout, max_bytes=max_bytes,
                                               stream_to=stream_to)
        loc = headers.get("location")
        if status in (301, 302, 303, 307, 308) and loc:
            cur = urljoin(cur, loc)
            continue
        return status, headers, body
    raise HTTPException(400, "Bahut zyada redirect — link roka gaya.")

def _safe_fetch_bytes(url, timeout=12, max_bytes=262144, max_redirects=5):
    status, headers, body = _safe_fetch(url, timeout=timeout, max_bytes=max_bytes,
                                        max_redirects=max_redirects)
    if status != 200:
        raise OSError(f"HTTP {status}")
    return body

def _safe_download(url, dest, max_bytes, timeout=30):
    status, headers, written = _safe_fetch(url, timeout=timeout, max_bytes=max_bytes,
                                           stream_to=dest)
    if status != 200:
        try: os.remove(dest)
        except Exception: pass
        raise OSError(f"HTTP {status}")
    return written

def _maybe_url(v):
    v=unquote((v or "").strip())
    if v.startswith(("http://","https://")): return v
    # kuch ad gateways destination base64 mein chhupate hain
    try:
        d=base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)).decode("utf-8","ignore").strip()
        if d.startswith(("http://","https://")): return d
    except Exception: pass
    return None
def _unwrap_param(u):
    qs=parse_qs(urlparse(u).query)
    for k in UNWRAP_PARAMS:
        for v in qs.get(k,[]):
            m=_maybe_url(v)
            if m and _host(m)!=_host(u): return m
    return None
def _strip_trackers(u):
    p=urlparse(u); qs=parse_qs(p.query)
    keep={k:v for k,v in qs.items() if k.lower() not in TRACK_PARAMS}
    from urllib.parse import urlencode
    return p._replace(query=urlencode(keep,doseq=True)).geturl()
def _html_next(body, base):
    """Meta-refresh / JS redirect / ad page mein chhupa destination link."""
    m=re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+content=["\'][^"\']*url=([^"\'>]+)', body, re.I)
    if m: return urljoin(base,_html.unescape(m.group(1).strip(" '\""))), "meta-refresh"
    m=re.search(r'(?:window\.location(?:\.href)?|location\.replace|location\.assign)\s*(?:=|\()\s*["\']([^"\']+)["\']', body)
    if m: return urljoin(base,_html.unescape(m.group(1))), "js-redirect"
    # ad gateway pages aksar destination ko data-*/href param mein rakhte hain
    for m in re.finditer(r'(?:href|data-url|data-href|data-target)=["\']([^"\']+)["\']', body, re.I):
        cand=urljoin(base,_html.unescape(m.group(1)))
        inner=_unwrap_param(cand)
        if inner: return inner, "page-param"
    return None, None

@app.post("/unshorten")
@_heavy
def unshorten(req: UnshortenReq):
    url=req.url.strip()
    if len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise HTTPException(400, "Sahi link daalo (http/https).")
    if not re.match(r"https?://", url, re.I): url="https://"+url
    hops, seen, cur, via, blocked = [], set(), url, "start", None
    for _ in range(25):  # ad loop lamba hota hai — poora rasta follow karo
        if cur in seen:
            blocked="loop"; hops.append({"url":cur,"kind":_kind(cur),"via":via,"status":None,"note":"yahi link dobara aa gaya (loop)"}); break
        seen.add(cur)
        hop={"url":cur,"kind":_kind(cur),"via":via,"status":None}
        hops.append(hop)
        if not _public_host(cur):
            blocked="private"; hop["note"]="private/local address — server se nahi khola"; break
        inner=_unwrap_param(cur)
        if inner and hop["kind"] in ("ad","shortener"):
            cur, via = inner, "hidden-param"; continue
        try:
            status, headers, raw = _safe_http_get(cur, timeout=12, max_bytes=262144)
            hop["status"]=status
            loc=headers.get("location")
            if status in (301,302,303,307,308) and loc:
                cur, via = urljoin(cur,loc), f"http-{status}"; continue
            body=raw.decode("utf-8","ignore") if "html" in (headers.get("content-type") or "") else ""
            if status in (401,403): blocked="login-or-blocked"
        except Exception:
            blocked="unreachable"; hop["note"]="link khula nahi"; break
        low=body.lower()
        if any(w in low for w in ("captcha","are you human","verify you are human","cf-turnstile","g-recaptcha","hcaptcha")):
            blocked="captcha"; hop["note"]="captcha hai — bypass nahi hoga"; break
        nxt, how = _html_next(body, cur) if body else (None,None)
        if nxt and nxt!=cur:
            cur, via = nxt, how; continue
        if hop["kind"]=="ad" and any(w in low for w in ("please wait","countdown","seconds","skip ad","get link","your link is almost ready")):
            blocked="ad-timer"; hop["note"]="ad timer wala page — asli link timer ke baad hi milta hai"
        break
    # Asli jagah = aakhri non-ad hop; agar aakhir ad page hai toh wahi, warning ke saath
    real=[h for h in hops if h["kind"]!="ad"]
    final=_strip_trackers((real[-1] if real else hops[-1])["url"]) if hops else url
    host=_host(final); warn=[]
    ad_n=sum(1 for h in hops if h["kind"]=="ad")
    if ad_n: warn.append(f"{ad_n} ad/fake redirect hop mile — woh hata kar asli jagah dikhayi hai")
    if blocked=="captcha": warn.append("Beech mein captcha hai — use bypass nahi kar sakte, asli link wahan ruk gaya")
    if blocked=="ad-timer": warn.append("Ad timer wala link hai — timer khatam hue bina asli link nahi milta")
    if blocked=="loop": warn.append("Link loop mein ghoom raha hai — asli jagah tak nahi pahuncha")
    if blocked=="login-or-blocked": warn.append("Site ne server ko roka (login/block) — aage ka rasta nahi dikha")
    if blocked=="private": warn.append("Link private/local address ki taraf ja raha tha — server ne use khola nahi, tum bhi mat kholo")
    if re.fullmatch(r"[\d.]+", host): warn.append("IP address wala link hai — khatarnak ho sakta hai")
    if "xn--" in host: warn.append("Naam nakli jaisa lagta hai (punycode) — dhyan se")
    if len(hops)>5: warn.append(f"Bahut zyada redirect ({len(hops)-1}) — shak hai")
    if _host(final) in SHORTENERS: warn.append("Aakhir mein bhi short link hai — asli jagah chhupi hai")
    if re.search(r"\.(exe|apk|scr|bat|msi)(\?|$)", final, re.I): warn.append("Program file download hogi — mat kholo agar bharosa nahi")
    if final.startswith("http://"): warn.append("HTTPS nahi hai — surakshit nahi")
    return {"chain":[h["url"] for h in hops], "hops":hops, "final":final,
            "ad_hops":ad_n, "reached_final": blocked is None and hops[-1]["kind"]!="ad",
            "blocked":blocked, "suspicious":bool(warn), "warnings":warn}

# --- Extra tools: batch, thumbnail, edit, merge, bg music, shortener, speed ---
def _job():
    return _make_job_dir()

@app.post("/batch")
@_heavy
def batch(req: BatchReq):
    if len(req.urls) > 5: raise HTTPException(400, "Ek baar mein zyada se zyada 5 link.")
    urls = [guard_url(u) for u in req.urls if u.strip()]
    if not urls: raise HTTPException(400, "Kam se kam ek sahi link daalo (zyada se zyada 5).")
    job, d = _job(); errors = []
    for i, u in enumerate(urls, 1):
        sub = os.path.join(d, f"b{i}"); os.makedirs(sub)
        try:
            if req.type == "audio":
                br = min(max(int(req.bitrate or 320), 64), 320)
                ytdlp(u, sub, ["-x", "--audio-format", "mp3", "--audio-quality", f"{br}K",
                               "-o", os.path.join(sub, f"out-{i}-%(title).50s.%(ext)s")])
            else:
                src = fetch(u, sub, req.quality)
                shutil.move(src, os.path.join(sub, f"out-{i}-video" + os.path.splitext(src)[1]))
        except HTTPException as e:
            errors.append({"url": u, "error": str(e.detail)})
    out = listing(d, job); out["errors"] = errors; return out

@app.post("/thumbnail")
@_heavy
def thumbnail(req: UrlReq):
    guard_url(req.url); job, d = _job()
    # FAST PATH: YouTube thumbnail seedha i.ytimg.com se — yt-dlp extraction nahi (52s -> ~1s)
    vid = yt_id(req.url)
    if vid:
        for name in ("maxresdefault", "sddefault", "hqdefault"):
            try:
                data = _safe_fetch_bytes(f"https://i.ytimg.com/vi/{vid}/{name}.jpg",
                                         timeout=10, max_bytes=5_000_000)
                if len(data) > 5000:
                    with open(os.path.join(d, "out-thumbnail-hd.jpg"), "wb") as fh: fh.write(data)
                    return listing(d, job)
            except Exception: pass
    # Generic: page ka og:image (tez), warna yt-dlp kam retries ke saath.
    # Both the page fetch (redirects!) and the og:image URL (page-controlled)
    # go through the pinned, hop-validating fetcher with size caps.
    try:
        page = _safe_fetch_bytes(req.url, timeout=8, max_bytes=400000).decode("utf-8", "ignore")
        m = re.search(r'property="og:image"[^>]*content="([^"]+)"', page) or re.search(r'content="([^"]+)"[^>]*property="og:image"', page)
        if m:
            img_url = urljoin(req.url, _html.unescape(m.group(1)))
            data = _safe_fetch_bytes(img_url, timeout=10, max_bytes=5_000_000)
            if len(data) > 3000:
                with open(os.path.join(d, "out-thumbnail.jpg"), "wb") as fh: fh.write(data)
                return listing(d, job)
    except Exception: pass
    ytdlp(req.url, d, ["--skip-download", "--write-thumbnail", "--convert-thumbnails", "jpg",
                       "--retries", "2", "-o", os.path.join(d, "out-thumbnail.%(ext)s")])
    out = listing(d, job)
    if not out["files"]: raise HTTPException(400, "Thumbnail nahi mila is link par.")
    return out

@app.post("/edit")
@_heavy
def edit(req: EditReq):
    guard_url(req.url)
    job, d = _job(); src = fetch(req.url, d, 1080)
    a, b = secs(req.start), secs(req.end)
    if a is not None and b is not None and b <= a:
        raise HTTPException(400, "End time start se bada rakho.")
    pre = (["-ss", str(a)] if a else []) + (["-to", str(b)] if b is not None else [])
    enc = ["-c:v", "libx264", "-crf", "24", "-preset", "ultrafast", "-threads", "1",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]
    if req.action == "speed":
        f = min(max(req.speed, 0.25), 4.0)
        run(["ffmpeg", "-y"] + pre + ["-i", src, "-filter:v", f"setpts=PTS/{f}",
             "-filter:a", f"atempo={f}"] + enc + [os.path.join(d, "out-speed.mp4")])
    elif req.action == "reverse":
        run(["ffmpeg", "-y"] + pre + ["-i", src, "-vf", "reverse", "-af", "areverse"] + enc +
            [os.path.join(d, "out-reverse.mp4")])
    elif req.action == "compress":
        run(["ffmpeg", "-y"] + pre + ["-i", src, "-vf", "scale='min(720,iw)':-2",
             "-c:v", "libx264", "-crf", "32", "-preset", "ultrafast", "-threads", "1",
             "-maxrate", "1M", "-bufsize", "2M", "-c:a", "aac", "-b:a", "96k",
             "-movflags", "+faststart", os.path.join(d, "out-compressed.mp4")])
    elif req.action == "gif":
        run(["ffmpeg", "-y"] + pre + ["-i", src, "-vf",
             "fps=12,scale=480:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
             os.path.join(d, "out-clip.gif")])
    else:
        raise HTTPException(400, "Ye edit option nahi hai.")
    os.remove(src); return listing(d, job)

def _has_audio(src):
    try:
        r=subprocess.run(["ffprobe","-v","quiet","-select_streams","a","-show_entries","stream=index","-of","csv=p=0",src],capture_output=True,text=True,timeout=15)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Media jaanch mein time lag gaya — dobara try karo.")
    return bool(r.stdout.strip())
def _norm(src, d, name):
    out = os.path.join(d, name + ".mp4")
    if not _has_audio(src):
        run(["ffmpeg","-y","-i",src,"-f","lavfi","-i","anullsrc=channel_layout=stereo:sample_rate=44100",
             "-vf","scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30",
             "-shortest","-c:v","libx264","-crf","24","-preset","ultrafast","-threads","1","-c:a","aac","-b:a","128k",out])
        return out
    run(["ffmpeg", "-y", "-i", src, "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
         "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30", "-c:v", "libx264", "-crf", "24",
         "-preset", "ultrafast", "-threads", "1", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", out])
    return out

@app.post("/merge")
@_heavy
def merge(req: MergeReq):
    guard_url(req.url1); guard_url(req.url2)
    job, d = _job()
    v1 = _norm(fetch(req.url1, d, 1080, "src1"), d, "n1")
    v2 = _norm(fetch(req.url2, d, 1080, "src2"), d, "n2")
    lst = os.path.join(d, "list.txt"); open(lst, "w").write(f"file '{v1}'\nfile '{v2}'\n")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy",
         "-movflags", "+faststart", os.path.join(d, "out-merged.mp4")])
    for p in glob.glob(d + "/src*") + [v1, v2, lst]:
        try: os.remove(p)
        except Exception: pass
    return listing(d, job)

@app.post("/bgmusic")
@_heavy
def bgmusic(req: BgReq):
    guard_url(req.url); guard_url(req.music_url)
    job, d = _job(); src = fetch(req.url, d, 1080)
    ytdlp(req.music_url, d, ["-x", "--audio-format", "mp3", "--audio-quality", "192K",
                             "-o", os.path.join(d, "music.%(ext)s")])
    mus = [p for p in glob.glob(d + "/music.*") if not p.endswith(".part")]
    if not mus: raise HTTPException(400, "Music download nahi hua.")
    vol = min(max(req.volume, 0.05), 1.0)
    if _has_audio(src):
        run(["ffmpeg", "-y", "-i", src, "-stream_loop", "-1", "-i", mus[0],
             "-filter_complex", f"[1:a]volume={vol}[bg];[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2[a]",
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
             "-shortest", "-movflags", "+faststart", os.path.join(d, "out-bgmusic.mp4")])
    else:
        run(["ffmpeg", "-y", "-i", src, "-stream_loop", "-1", "-i", mus[0],
             "-filter_complex", f"[1:a]volume={vol}[a]", "-map", "0:v", "-map", "[a]",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
             "-movflags", "+faststart", os.path.join(d, "out-bgmusic.mp4")])
    os.remove(src); os.remove(mus[0]); return listing(d, job)

_db_lock = threading.Lock()
def _db():
    c = sqlite3.connect(os.path.join(ROOT, "clipkaro.db"), timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS shortlinks(code TEXT PRIMARY KEY, url TEXT, created INTEGER)")
    return c
@app.post("/shorten")
def shorten(req: UrlReq):
    url = guard_url(req.url)
    if re.search(r"\.(exe|apk|scr|bat|msi)(\?|$)", url, re.I):
        raise HTTPException(400, "Program file wala link short nahi hoga (abuse rokne ke liye).")
    with _db_lock, contextlib.closing(_db()) as c:
        row = c.execute("SELECT code FROM shortlinks WHERE url=?", (url,)).fetchone()
        if row: return {"code": row[0], "url": url}
        for _ in range(20):
            code = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
            try:
                c.execute("INSERT INTO shortlinks VALUES(?,?,?)", (code, url, int(time.time()))); c.commit()
                return {"code": code, "url": url}
            except sqlite3.IntegrityError:
                continue
    raise HTTPException(500, "Chhota link nahi ban paya, dobara try karo.")
@app.get("/s/{code}")
def short_go(code: str):
    if not re.fullmatch(r"[A-Za-z0-9]{4,16}", code):
        raise HTTPException(404, "Ye chhota link nahi mila.")
    with _db_lock, contextlib.closing(_db()) as c:
        row = c.execute("SELECT url FROM shortlinks WHERE code=?", (code,)).fetchone()
    if not row: raise HTTPException(404, "Ye chhota link nahi mila (muft server restart par purane link mit sakte hain).")
    return RedirectResponse(row[0], status_code=302)

@app.get("/ping")
def ping(): return {"ok": True}
@app.get("/speeddata")
def speeddata(mb: int = 5):
    mb = min(max(mb, 1), 20)
    return Response(os.urandom(mb * 1024 * 1024), media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"})

@app.post("/info")
@_heavy
def info(req: UrlReq):
    url = clean_url(guard_url(req.url))
    last_err = ""
    for args in YT_ATTEMPTS:
        try:
            r = run(["yt-dlp", "-J", "--flat-playlist", "--playlist-end", "5"] + args + [url], timeout=90)
            j = json.loads(r.stdout)
            return {"title": j.get("title"), "duration": j.get("duration"),
                    "thumbnail": j.get("thumbnail"), "extractor": j.get("extractor_key"),
                    "is_playlist": bool(j.get("entries")), "count": len(j.get("entries") or [])}
        except HTTPException as e:
            if "youtube" not in url and "youtu.be" not in url: raise
            last_err = e.detail
    vid = yt_id(url)
    if vid:
        try:
            api_url = f"https://yt.chocolatemoo53.com/api/v1/videos/{vid}?fields=title,lengthSeconds"
            try: raw = _safe_fetch_bytes(api_url, timeout=30, max_bytes=2_000_000)
            except Exception: raw = _proxy_fetch_bytes(api_url)
            j = json.loads(raw)
            return {"title": j.get("title"), "duration": j.get("lengthSeconds"),
                    "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    "extractor": "youtube", "is_playlist": False, "count": 0}
        except Exception:
            pass
    raise HTTPException(400, f"Is link ki jaankari nahi mili. [{last_err}]")



# --- Cleanup: expired job dirs/records, stale rate buckets (throttled) ---
_last_cleanup = 0.0
def _cleanup_expired(force=False):
    global _last_cleanup
    now = time.time()
    if not force and now - _last_cleanup < 600:
        return
    _last_cleanup = now
    try:
        for dname in os.listdir(ROOT):
            if not re.fullmatch(r"[a-f0-9]{12,32}", dname):
                continue
            dp = os.path.join(ROOT, dname)
            try:
                if now - os.path.getmtime(dp) > 21600:  # 6 ghante
                    if os.path.islink(dp) or not os.path.isdir(dp):
                        os.unlink(dp)
                    else:
                        shutil.rmtree(dp, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass
    with _lock:
        for k in [k for k, v in _buckets.items() if not v or now - v[-1] >= 60]:
            _buckets.pop(k, None)
    for jid in [j for j, v in list(_jobs.items()) if now - v.get("created", now) > 21600]:
        _jobs.pop(jid, None)
    if len(_jobs) > 200:  # oldest finished first; never evict running jobs
        for jid, v in sorted(_jobs.items(), key=lambda kv: kv[1].get("created", 0)):
            if len(_jobs) <= 200: break
            if v.get("status") != "running":
                _jobs.pop(jid, None)

# --- Async jobs with REAL % progress (frontend poll karta hai) ---
_jobs = {}
_JOBS_FILE = os.path.join(ROOT, "jobs.json")
def _persist_jobs():
    try:
        tmp = _JOBS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_jobs, fh)
        os.replace(tmp, _JOBS_FILE)
    except OSError:
        pass
def _load_jobs():
    try:
        with open(_JOBS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        now = time.time()
        for jid, j in data.items():
            if not isinstance(j, dict) or now - j.get("created", now) > 21600:
                continue
            if j.get("status") == "running":
                j.update(status="error", error="Server restart ho gaya — dobara try karo.")
            _jobs[jid] = j
    except (OSError, ValueError):
        pass
_load_jobs()
_JOB_TOOLS = {}
_MAX_PENDING = 10  # 2 running + 8 queued; beyond that reject, don't spawn threads
_pending = 0
_pending_lock = threading.Lock()
def _register_jobs():
    _JOB_TOOLS.update({
        "shorts": (shorts, ShortsReq), "download": (download, DlReq), "batch": (batch, BatchReq),
        "edit": (edit, EditReq), "merge": (merge, MergeReq), "bgmusic": (bgmusic, BgReq),
        "thumbnail": (thumbnail, UrlReq), "unshorten": (unshorten, UnshortenReq),
        "shorten": (shorten, UrlReq), "info": (info, UrlReq)})
_register_jobs()

@app.post("/job/{tool}")
def job_start(tool: str, body: dict):
    global _pending
    if tool not in _JOB_TOOLS: raise HTTPException(404, "Tool nahi mila.")
    fn, model = _JOB_TOOLS[tool]
    try:
        req = model(**body)  # validate now: 422, not a doomed background job
    except ValidationError:
        raise HTTPException(422, "Galat request — fields check karo.")
    _cleanup_expired()
    with _pending_lock:
        if _pending >= _MAX_PENDING:
            raise HTTPException(503, "Server busy hai — thodi der baad try karo.")
        _pending += 1
    jid = secrets.token_hex(16)  # 128-bit: job id is the ownership token
    _diag_event(tool,"RECEIVED",jid,status="running")
    _jobs[jid] = {"status": "running", "percent": 2, "stage": "Shuru ho raha hai",
                  "result": None, "error": None, "created": time.time()}
    _persist_jobs()
    def work():
        global _pending
        try:
            if not _job_sem.acquire(timeout=120):
                _jobs[jid].update(status="error", error="Server busy hai — thodi der baad try karo."); return
            _created.slot_held = True; _created.dirs = []
            _prog.cb = lambda pct, stage: _jobs[jid].update(percent=max(_jobs[jid]["percent"], pct), stage=stage)
            try:
                _diag_event(tool,"PROCESSING",jid)
                res = fn(req)
                _jobs[jid].update(status="done", percent=100, stage="Ho gaya", result=res); _persist_jobs()
                _diag_event(tool,"COMPLETED",jid,status="done",files_count=len(res.get("files",[])) if isinstance(res,dict) else 0)
            except HTTPException as e:
                for d in _created.dirs: shutil.rmtree(d, ignore_errors=True)
                _jobs[jid].update(status="error", error=str(e.detail)); _persist_jobs()
                _diag_event(tool,"FAILED",jid,status="error",error_category="http_exception")
            except Exception as e:
                for d in _created.dirs: shutil.rmtree(d, ignore_errors=True)
                print("JOB FAIL:", tool, type(e).__name__, str(e)[:200], flush=True)
                _jobs[jid].update(status="error", error="Kaam nahi ho paya — dobara try karo."); _persist_jobs()
                _diag_event(tool,"FAILED",jid,status="error",error_category=type(e).__name__)
            finally:
                _created.slot_held = False; _created.dirs = []
                _job_sem.release()
        finally:
            with _pending_lock:
                _pending -= 1
    try:
        threading.Thread(target=work, daemon=True).start()
    except Exception:
        with _pending_lock:
            _pending -= 1
        _jobs.pop(jid, None)
        raise HTTPException(503, "Server busy hai — thodi der baad try karo.")
    return {"job_id": jid}

@app.get("/job/{jid}")
def job_status(jid: str):
    if not re.fullmatch(_JOB_ID_RE, jid):
        raise HTTPException(404, "Job nahi mila.")
    j = _jobs.get(jid)
    if not j: raise HTTPException(404, "Job nahi mila — server restart hua hoga, dobara try karo.")
    return {k: v for k, v in j.items() if k != "created"}
