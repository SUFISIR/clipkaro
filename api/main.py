import os, re, shutil, subprocess, uuid, glob
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="ClipKaro API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
ROOT = "/tmp/clipkaro"; os.makedirs(ROOT, exist_ok=True)

class ShortsReq(BaseModel):
    url: str; start: str | None = None; end: str | None = None; part: int = 180
class DlReq(BaseModel):
    url: str; type: str = "video"

def secs(t):
    if not t: return None
    p = [float(x) for x in t.strip().split(":")]
    return sum(v * 60 ** i for i, v in enumerate(reversed(p)))

def clean_url(url):
    # YouTube share params (?is=, ?si=, feature=) hatao — kabhi extractor atakta hai
    from urllib.parse import urlparse, parse_qs, urlencode
    p = urlparse(url.strip())
    if "youtube" in (p.hostname or "") or (p.hostname or "").endswith("youtu.be"):
        keep = {k: v for k, v in parse_qs(p.query).items() if k in ("v", "list", "t")}
        return p._replace(query=urlencode(keep, doseq=True)).geturl()
    return url.strip()

YT_ARGS = ["-4", "--js-runtimes", "deno",
           "--extractor-args", "youtube:player_client=default,mweb;getpot_bgutil_baseurl=http://127.0.0.1:4416"]
YT_FALLBACK = ["-4", "--js-runtimes", "deno",
               "--extractor-args", "youtube:player_client=tv,android_vr,web_safari,mweb;getpot_bgutil_baseurl=http://127.0.0.1:4416"]

def run(cmd, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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

def ytdlp(url, d, extra):
    url = clean_url(url)
    base = ["yt-dlp", "-N", "4", "--http-chunk-size", "10M", "--retries", "10",
            "--fragment-retries", "10", "--no-playlist"] + extra
    try:
        return run(base + YT_ARGS + [url])
    except HTTPException as e:
        if "youtube" not in url and "youtu.be" not in url: raise
        print("YT retry fallback clients:", e.detail, flush=True)
        for p in glob.glob(d + "/*"): os.remove(p)
        return run(base + YT_FALLBACK + [url])

def fetch(url, d):
    ytdlp(url, d, ["-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
                   "-o", os.path.join(d, "source.%(ext)s")])
    v = [p for p in glob.glob(d + "/source.*") if not p.endswith((".part",))]
    if not v: raise HTTPException(400, "Video download nahi hui.")
    return v[0]

def listing(d, job):
    files = []
    for p in sorted(glob.glob(d + "/out*")):
        files.append({"name": os.path.basename(p), "size_mb": round(os.path.getsize(p) / 1e6, 2),
                      "url": f"/file/{job}/{os.path.basename(p)}"})
    return {"files": files}

@app.get("/health")
def health():
    def ver(c):
        try: return subprocess.run(c, capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
        except Exception: return None
    return {"ok": True, "yt_dlp": ver(["yt-dlp", "--version"]),
            "deno": ver(["deno", "--version"]), "node": ver(["node", "--version"])}

@app.post("/shorts")
def shorts(req: ShortsReq):
    if not req.url.startswith("http"): raise HTTPException(400, "Sahi link daalo.")
    job = uuid.uuid4().hex[:12]; d = os.path.join(ROOT, job); os.makedirs(d)
    src = fetch(req.url, d)
    dur = float(run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "csv=p=0", src]).stdout.strip() or 0)
    req.part = min(max(req.part, 10), 180)  # YouTube Shorts max 3 min
    s, e = secs(req.start) or 0, secs(req.end) or dur
    if e <= s: raise HTTPException(400, "End time start se bada rakho.")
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
        ytdlp(req.url, d, ["-x", "--audio-format", "mp3", "--audio-quality", "0",
                           "-o", os.path.join(d, "out-audio.%(ext)s")])
    else:
        src = fetch(req.url, d)
        shutil.move(src, os.path.join(d, "out-video" + os.path.splitext(src)[1]))
    return listing(d, job)

@app.get("/file/{job}/{name}")
def file(job: str, name: str):
    p = os.path.join(ROOT, os.path.basename(job), os.path.basename(name))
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
    """SSRF guard: private/local address par server se request mat bhejo."""
    h=_host(u)
    if not h or h in ("localhost",) or h.endswith((".local",".internal")): return False
    try:
        for info in socket.getaddrinfo(h, None):
            ip=ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast: return False
    except Exception: return False
    return True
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
