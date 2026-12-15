import os, re, shutil, subprocess, uuid, glob, json, secrets, string, time, sqlite3, threading
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, RedirectResponse
from pydantic import BaseModel

app = FastAPI(title="ClipKaro API")
app.add_middleware(CORSMiddleware, allow_origins=["https://clipkaro.pages.dev","http://localhost:8000","http://127.0.0.1:8000"], allow_methods=["GET","POST"], allow_headers=["Content-Type"])
# Rate limiting / spam protection (per IP, in-memory)
from fastapi import Request
from fastapi.responses import JSONResponse
_hits = {}; _lock = threading.Lock()
HEAVY = ("/shorts","/download","/batch","/edit","/merge","/bgmusic","/thumbnail")
@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.method == "POST" and int(request.headers.get("content-length") or 0) > 65536:
        return JSONResponse({"detail":"Request bahut badi hai."}, status_code=413)
    if request.method == "POST":
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
        limit = 12 if request.url.path.startswith(HEAVY) else 30
        now = time.time()
        with _lock:
            _hits[ip] = [t for t in _hits.get(ip, []) if now - t < 60]
            if len(_hits[ip]) >= limit:
                return JSONResponse({"detail": "Bahut zyada request — 1 minute ruk kar phir try karo."}, status_code=429)
            _hits[ip].append(now)
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"]="nosniff"; resp.headers["X-Frame-Options"]="DENY"
    resp.headers["Referrer-Policy"]="no-referrer"; resp.headers["Permissions-Policy"]="camera=(), microphone=(), geolocation=()"
    return resp
ROOT = "/tmp/clipkaro"; os.makedirs(ROOT, exist_ok=True)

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
        if not 1 <= len(parts) <= 3 or any(not re.fullmatch(r"\\d+(?:\\.\\d+)?", x) for x in parts):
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
    if "youtube" in (p.hostname or "") or (p.hostname or "").endswith("youtu.be"):
        keep = {k: v for k, v in parse_qs(p.query).items() if k in ("v", "list", "t")}
        return p._replace(query=urlencode(keep, doseq=True)).geturl()
    return url.strip()

def guard_url(url):
    from urllib.parse import urlparse as _u
    url=(url or "").strip()
    if len(url)>2048 or not url.startswith(("http://","https://")): raise HTTPException(400,"Sahi link daalo (http/https).")
    pp=_u(url)
    if pp.username or pp.password: raise HTTPException(400,"Password wala link nahi chalega.")
    if not _public_host(url): raise HTTPException(400,"Private/local address wala link nahi chalega.")
    return url
YT_ARGS = ["-4", "--proxy", "socks5://127.0.0.1:1080", "--js-runtimes", "deno",
           "--extractor-args", "youtube:player_client=mweb,tv,web_safari"]
YT_FALLBACK = ["-4", "--js-runtimes", "deno",
               "--extractor-args", "youtube:player_client=tv,android_vr,default"]

_prog = threading.local()
def _set_prog(pct, stage):
    cb = getattr(_prog, "cb", None)
    if cb:
        try: cb(max(0, min(99, int(pct))), stage)
        except Exception: pass

def run(cmd, timeout=600):
    # Stream output taaki real % progress mile (yt-dlp download %, ffmpeg time)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
    lines = []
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
            lines.append(line)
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
        last = err[-1][:300] if err else ""
        print("CMD FAIL:", cmd[0], last, flush=True)
        if "Sign in to confirm" in last or "not a bot" in last:
            raise HTTPException(502, "YouTube ne server ko bot samajh kar roka — thodi der baad phir try karo, ya chat mein link bhejo.")
        if "Private video" in last or "login" in last.lower():
            raise HTTPException(400, "Ye private/login wali video hai — nahi chalegi.")
        raise HTTPException(400, f"Video nahi mili — link check karo. ({last})" if last else "Video nahi mili — link check karo.")
    return r

def ytdlp(url, d, extra, playlist=False):
    url = clean_url(guard_url(url))
    base = ["yt-dlp", "--newline", "-N", "8", "--http-chunk-size", "10M", "--retries", "10",
            "--fragment-retries", "10"] + ([] if playlist else ["--no-playlist"]) + extra
    try:
        return run(base + YT_ARGS + [url])
    except HTTPException as e:
        if "youtube" not in url and "youtu.be" not in url: raise
        print("YT retry fallback clients:", e.detail, flush=True)
        for p in glob.glob(d + "/*"): os.remove(p)
        return run(base + YT_FALLBACK + [url])

def yt_id(url):
    m = re.search(r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|live/|embed/))([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None

def invidious_fetch(url, d, height=1080, name="source", audio_only=False):
    """YouTube bot-wall fallback: Invidious instance se stream lekar download."""
    import urllib.request, json as _json
    vid = yt_id(url)
    if not vid: raise HTTPException(502, "YouTube ne server ko roka — chat mein link bhejo.")
    instances = ["https://yt.chocolatemoo53.com"]
    try:
        req = urllib.request.Request("https://api.invidious.io/instances.json", headers={"User-Agent": "ClipKaro/1.0"})
        data = _json.loads(urllib.request.urlopen(req, timeout=15).read())
        instances += [x[1]["uri"] for x in data if x[1].get("type") == "https" and x[1].get("api")]
    except Exception: pass
    for inst in dict.fromkeys(instances):
        try:
            req = urllib.request.Request(f"{inst}/api/v1/videos/{vid}?fields=title,adaptiveFormats",
                                         headers={"User-Agent": "ClipKaro/1.0"})
            info = _json.loads(urllib.request.urlopen(req, timeout=30).read())
            fmts = info.get("adaptiveFormats") or []
            def hgt(f):
                m = re.match(r"(\d+)p", f.get("qualityLabel") or "")
                return int(m.group(1)) if m else 0
            audios = [f for f in fmts if (f.get("type") or "").startswith("audio/mp4")]
            audio = max(audios, key=lambda f: int(f.get("bitrate") or 0), default=None)
            if not audio: continue
            if audio_only:
                tmp = os.path.join(d, "tmp-audio.m4a")
                run(["curl", "-sL", "--retry", "3", "-o", tmp, audio["url"]])
                out = os.path.join(d, "out-audio.mp3")
                run(["ffmpeg", "-y", "-i", tmp, "-c:a", "libmp3lame", "-q:a", "0", out])
                os.remove(tmp)
                return out
            videos = [f for f in fmts if (f.get("type") or "").startswith("video/mp4") and 0 < hgt(f) <= height]
            if not videos: continue
            video = max(videos, key=hgt)
            print(f"Invidious fallback {inst} {hgt(video)}p", flush=True)
            vp, ap = os.path.join(d, "tmp-v.mp4"), os.path.join(d, "tmp-a.m4a")
            run(["curl", "-sL", "--retry", "3", "-o", vp, video["url"]])
            run(["curl", "-sL", "--retry", "3", "-o", ap, audio["url"]])
            out = os.path.join(d, name + ".mp4")
            run(["ffmpeg", "-y", "-i", vp, "-i", ap, "-c", "copy", "-movflags", "+faststart", out])
            os.remove(vp); os.remove(ap)
            if os.path.getsize(out) > 10000: return out
        except Exception as e:
            print("Invidious fail", inst, str(e)[:150], flush=True)
    raise HTTPException(502, "YouTube ne server ko bot samajh kar roka — thodi der baad try karo, ya chat mein link bhejo.")

def fetch(url, d, height=1080, name="source"):
    height = min(max(int(height or 1080), 144), 2160)
    try:
        ytdlp(url, d, ["-f", f"bv*[height<={height}]+ba/b[height<={height}]/b", "--merge-output-format", "mp4",
                       "-o", os.path.join(d, name + ".%(ext)s")])
    except HTTPException:
        if yt_id(url): return invidious_fetch(url, d, height, name)
        raise
    v = [p for p in glob.glob(d + "/" + name + ".*") if not p.endswith((".part",))]
    if not v: raise HTTPException(400, "Video download nahi hui.")
    return v[0]

def listing(d, job):
    files = []
    for p in sorted(glob.glob(d + "/**/out*", recursive=True)):
        files.append({"name": os.path.basename(p), "size_mb": round(os.path.getsize(p) / 1e6, 2),
                      "url": f"/file/{job}/{os.path.relpath(p, d)}"})
    return {"files": files}

@app.get("/health")
def health():
    def ver(c):
        try: return subprocess.run(c, capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
        except Exception: return None
    return {"ok": True, "yt_dlp": ver(["yt-dlp", "--version"]),
            "deno": ver(["deno", "--version"])}

@app.post("/shorts")
def shorts(req: ShortsReq):
    if not req.url.startswith("http"): raise HTTPException(400, "Sahi link daalo.")
    job = uuid.uuid4().hex[:12]; d = os.path.join(ROOT, job); os.makedirs(d)
    src = fetch(req.url, d, req.quality)
    dur = float(run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "csv=p=0", src]).stdout.strip() or 0)
    req.part = min(max(req.part, 10), 180)  # YouTube Shorts max 3 min
    s, e = secs(req.start) or 0, secs(req.end) or dur
    if s < 0 or e <= s: raise HTTPException(400, "End time start se bada rakho.")
    if (req.start or req.end) and e - s > 180: raise HTTPException(400, "Shorts clip zyada se zyada 3 minute (180s) ki hogi.")
    if dur and s >= dur: raise HTTPException(400, "Start time video ki length se bahar hai.")
    spans = [(s, e)] if (req.start or req.end) else \
        [(s + i * req.part, min(s + (i + 1) * req.part, e)) for i in range(int((e - s + req.part - 1) // req.part))][:10]
    vf = ("scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1")
    for i, (a, b) in enumerate(spans, 1):
        run(["ffmpeg", "-y", "-ss", str(a), "-to", str(b), "-i", src, "-vf", vf,
             "-c:v", "libx264", "-crf", "24", "-preset", "ultrafast", "-threads", "1", "-maxrate", "4M",
             "-bufsize", "8M", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
             os.path.join(d, f"out-clip{i:02d}.mp4")])
    os.remove(src)
    return listing(d, job)

@app.post("/download")
def download(req: DlReq):
    if not req.url.startswith("http"): raise HTTPException(400, "Sahi link daalo.")
    job = uuid.uuid4().hex[:12]; d = os.path.join(ROOT, job); os.makedirs(d)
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

@app.get("/file/{job}/{name:path}")
def file(job: str, name: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job):
        raise HTTPException(404, "File nahi mila.")
    if not name or "\\\\" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise HTTPException(400, "Galat file path.")
    base = os.path.realpath(os.path.join(ROOT, job))
    p = os.path.realpath(os.path.join(base, name))
    if os.path.commonpath([base, p]) != base: raise HTTPException(400, "Galat path.")
    if not os.path.exists(p): raise HTTPException(404, "File gayab hai, dobara banao.")
    return FileResponse(p, filename=os.path.basename(name), headers={"Cache-Control": "public, max-age=86400", "Accept-Ranges": "bytes"})


# --- Link unshortener: follows ad-redirect loops server-side ---
import urllib.request, urllib.error, base64, html as _html, ipaddress, socket
from urllib.parse import urlparse, urljoin, parse_qs, unquote
SHORTENERS = {"bit.ly","tinyurl.com","t.co","goo.gl","ow.ly","is.gd","buff.ly","cutt.ly","rebrand.ly","shorturl.at","rb.gy","tiny.cc","s.id","bl.ink","lnkd.in","youtu.be","fb.watch","amzn.to","geni.us"}
# Ad / paid-link / tracker gateways: user ko fake ad page dikha kar ghumate hain
AD_HOSTS = {"linkvertise.com","link-to.net","direct-link.net","adf.ly","ouo.io","ouo.press","sh.st","bc.vc","exe.io","gplinks.co","gplinks.in","droplink.co","link1s.com","shrinkearn.com","adlinkfly.com","short.am","za.gl","fc.lc","adshort.co","shrinkme.io","shrinkme.ink","shortly.xyz","clk.sh","zagl.io","earn4link.in","rocklinks.net","tnshort.net","mdiskshortner.link","short2url.in","urlshortx.com","paisalive.com","linkbnao.com","shortingly.me","viplinks.in","du-link.in","megaurl.in","getlink.in","indianshortner.com","adlink.click","linkrex.net","shorte.st","moourl.com","tny.im","ity.im","q.gs","j.gs","adcrun.ch","shrinkto.click","clickscoin.com","linkpoi.in","arolinks.com","tnlink.in","vearnl.com","pglink.in","shorten.ink","oko.sh","ay.link","sub2unlock.com","loot-link.com","lootlink.org","mboost.me","social-unlock.com","work.ink","bstlar.com","cety.app","boost.ink","rekonise.com","letsboost.net"}
AD_SUFFIXES = (".linkvertise.com",)
TRACK_PARAMS = {"utm_source","utm_medium","utm_campaign","utm_term","utm_content","fbclid","gclid","dclid","msclkid","mc_cid","mc_eid","igshid","ref_src","_ga","yclid","twclid","s_kwcid","vero_id","wickedid","oly_enc_id","oly_anon_id","rb_clickid","s_cid","mkt_tok"}
UNWRAP_PARAMS = ("url","u","target","dest","destination","redirect","redirect_url","redirecturl","to","link","out","go","r","q","href","next","return","returnurl","continue")
class UnshortenReq(BaseModel):
    url: str
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None

def _host(u): return (urlparse(u).hostname or "").lower()
def _kind(u):
    h=_host(u)
    if h in AD_HOSTS or h.endswith(AD_SUFFIXES): return "ad"
    if h in SHORTENERS: return "shortener"
    return "site"
def _public_host(u):
    """Reject local, reserved and non-web destinations before server-side requests."""
    try:
        parsed = urlparse(u)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        port = parsed.port
        if port is not None and port not in (80, 443):
            return False
        h = parsed.hostname.rstrip(".").lower()
        if h == "localhost" or h.endswith((".localhost", ".local", ".internal", ".home", ".lan")):
            return False
        # Literal IPs are checked directly; DNS names must resolve exclusively to public IPs.
        try:
            addresses = [ipaddress.ip_address(h)]
        except ValueError:
            addresses = [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)]
        if not addresses:
            return False
        return all(ip.is_global and not (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_private or ip.is_reserved or ip.is_unspecified) for ip in addresses)
    except (ValueError, OSError, socket.gaierror):
        return False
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
def unshorten(req: UnshortenReq):
    url=req.url.strip()
    if not url.startswith("http"): url="https://"+url
    hops, seen, cur, via, blocked = [], set(), url, "start", None
    opener=urllib.request.build_opener(_NoRedirect)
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
            r=opener.open(urllib.request.Request(cur, headers={
                "User-Agent":"Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
                "Accept":"text/html,*/*"}), timeout=12)
            hop["status"]=r.status
            body=r.read(262144).decode("utf-8","ignore") if "html" in (r.headers.get("Content-Type") or "") else ""
        except urllib.error.HTTPError as e:
            hop["status"]=e.code
            loc=e.headers.get("Location")
            if e.code in (301,302,303,307,308) and loc:
                cur, via = urljoin(cur,loc), f"http-{e.code}"; continue
            try: body=e.read(262144).decode("utf-8","ignore")
            except Exception: body=""
            if e.code in (401,403): blocked="login-or-blocked"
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
    job = uuid.uuid4().hex[:12]
    d = os.path.join(ROOT, job)
    os.makedirs(d, mode=0o700, exist_ok=False)
    return job, d

@app.post("/batch")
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
def thumbnail(req: UrlReq):
    guard_url(req.url); job, d = _job()
    # FAST PATH: YouTube thumbnail seedha i.ytimg.com se — yt-dlp extraction nahi (52s -> ~1s)
    vid = yt_id(req.url)
    if vid:
        import urllib.request as _u
        for name in ("maxresdefault", "sddefault", "hqdefault"):
            try:
                data = _u.urlopen(f"https://i.ytimg.com/vi/{vid}/{name}.jpg", timeout=10).read()
                if len(data) > 5000:
                    open(os.path.join(d, "out-thumbnail-hd.jpg"), "wb").write(data)
                    return listing(d, job)
            except Exception: pass
    # Generic: page ka og:image (tez), warna yt-dlp kam retries ke saath
    try:
        import urllib.request as _u
        html = _u.urlopen(_u.Request(req.url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8).read(400000).decode("utf-8", "ignore")
        m = re.search(r'property="og:image"[^>]*content="([^"]+)"', html) or re.search(r'content="([^"]+)"[^>]*property="og:image"', html)
        if m:
            data = _u.urlopen(_u.Request(m.group(1).replace("&amp;", "&"), headers={"User-Agent": "Mozilla/5.0"}), timeout=10).read()
            if len(data) > 3000:
                open(os.path.join(d, "out-thumbnail.jpg"), "wb").write(data)
                return listing(d, job)
    except Exception: pass
    ytdlp(req.url, d, ["--skip-download", "--write-thumbnail", "--convert-thumbnails", "jpg",
                       "--retries", "2", "-o", os.path.join(d, "out-thumbnail.%(ext)s")])
    out = listing(d, job)
    if not out["files"]: raise HTTPException(400, "Thumbnail nahi mila is link par.")
    return out

@app.post("/edit")
def edit(req: EditReq):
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
def merge(req: MergeReq):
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
def bgmusic(req: BgReq):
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

_DB = os.path.join(ROOT, "clipkaro.db")
def _db():
    c = sqlite3.connect(_DB)
    c.execute("CREATE TABLE IF NOT EXISTS shortlinks(code TEXT PRIMARY KEY, url TEXT, created INTEGER)")
    return c
@app.post("/shorten")
def shorten(req: UrlReq):
    url = guard_url(req.url)
    from urllib.parse import urlparse as _up
    pp = _up(url)
    if re.search(r"\.(exe|apk|scr|bat|msi)(\?|$)", url, re.I):
        raise HTTPException(400, "Program file wala link short nahi hoga (abuse rokne ke liye).")
    c = _db()
    row = c.execute("SELECT code FROM shortlinks WHERE url=?", (url,)).fetchone()
    if row: return {"code": row[0], "url": url}
    for _ in range(20):
        code = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(6))
        try:
            c.execute("INSERT INTO shortlinks VALUES(?,?,?)", (code, url, int(time.time()))); c.commit()
            return {"code": code, "url": url}
        except sqlite3.IntegrityError:
            continue
    raise HTTPException(500, "Chhota link nahi ban paya, dobara try karo.")
@app.get("/s/{code}")
def short_go(code: str):
    row = _db().execute("SELECT url FROM shortlinks WHERE code=?", (code,)).fetchone()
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
def info(req: UrlReq):
    url = clean_url(guard_url(req.url))
    for args in (YT_ARGS, YT_FALLBACK):
        try:
            r = run(["yt-dlp", "-J", "--flat-playlist", "--playlist-end", "5"] + args + [url], timeout=90)
            j = json.loads(r.stdout)
            return {"title": j.get("title"), "duration": j.get("duration"),
                    "thumbnail": j.get("thumbnail"), "extractor": j.get("extractor_key"),
                    "is_playlist": bool(j.get("entries")), "count": len(j.get("entries") or [])}
        except HTTPException:
            if "youtube" not in url and "youtu.be" not in url: raise
    raise HTTPException(400, "Is link ki jaankari nahi mili.")



# --- Async jobs with REAL % progress (frontend poll karta hai) ---
_jobs = {}
_job_sem = threading.BoundedSemaphore(2)
_JOB_TOOLS = {}
def _register_jobs():
    _JOB_TOOLS.update({
        "shorts": (shorts, ShortsReq), "download": (download, DlReq), "batch": (batch, BatchReq),
        "edit": (edit, EditReq), "merge": (merge, MergeReq), "bgmusic": (bgmusic, BgReq),
        "thumbnail": (thumbnail, UrlReq), "unshorten": (unshorten, UnshortenReq),
        "shorten": (shorten, UrlReq), "info": (info, UrlReq)})
_register_jobs()

@app.post("/job/{tool}")
def job_start(tool: str, body: dict):
    if tool not in _JOB_TOOLS: raise HTTPException(404, "Tool nahi mila.")
    # purani files/jobs saaf (6 ghante) — disk bharne se roko
    try:
        now=time.time()
        for dname in os.listdir(ROOT):
            dp=os.path.join(ROOT,dname)
            if os.path.isdir(dp) and now-os.path.getmtime(dp)>21600: shutil.rmtree(dp,ignore_errors=True)
        if len(_jobs)>200:
            for k in list(_jobs)[:len(_jobs)-200]: _jobs.pop(k,None)
    except Exception: pass
    jid = uuid.uuid4().hex[:12]
    _jobs[jid] = {"status": "running", "percent": 2, "stage": "Shuru ho raha hai", "result": None, "error": None}
    def work():
        if not _job_sem.acquire(timeout=120):
            _jobs[jid].update(status="error", error="Server busy hai — thodi der baad try karo."); return
        fn, model = _JOB_TOOLS[tool]
        _prog.cb = lambda pct, stage: _jobs[jid].update(percent=max(_jobs[jid]["percent"], pct), stage=stage)
        try:
            res = fn(model(**body))
            _jobs[jid].update(status="done", percent=100, stage="Ho gaya", result=res)
        except HTTPException as e:
            _jobs[jid].update(status="error", error=str(e.detail))
        except Exception as e:
            _jobs[jid].update(status="error", error=str(e)[:300])
        finally:
            _job_sem.release()
    threading.Thread(target=work, daemon=True).start()
    return {"job_id": jid}

@app.get("/job/{jid}")
def job_status(jid: str):
    if not re.fullmatch(r"[a-f0-9]{12}", jid):
        raise HTTPException(404, "Job nahi mila.")
    j = _jobs.get(jid)
    if not j: raise HTTPException(404, "Job nahi mila — server restart hua hoga, dobara try karo.")
    return j
