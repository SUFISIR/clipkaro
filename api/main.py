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

def run(cmd, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode: raise HTTPException(400, "Video nahi mili — link check karo, private/login wali video nahi chalegi.")
    return r

def fetch(url, d):
    run(["yt-dlp", "-N", "8", "--http-chunk-size", "10M", "--retries", "10", "--fragment-retries", "10",
         "-f", "bv*+ba/b", "--merge-output-format", "mp4", "--no-playlist",
         "-o", os.path.join(d, "source.%(ext)s"), url])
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
def health(): return {"ok": True}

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
             "-c:v", "libx264", "-crf", "24", "-preset", "veryfast", "-maxrate", "4M",
             "-bufsize", "8M", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
             os.path.join(d, f"out-clip{i:02d}.mp4")])
    os.remove(src)
    return listing(d, job)

@app.post("/download")
def download(req: DlReq):
    if not req.url.startswith("http"): raise HTTPException(400, "Sahi link daalo.")
    job = uuid.uuid4().hex[:12]; d = os.path.join(ROOT, job); os.makedirs(d)
    if req.type == "audio":
        run(["yt-dlp", "-N", "8", "--http-chunk-size", "10M", "--retries", "10", "-x", "--audio-format", "mp3", "--audio-quality", "0", "--no-playlist",
             "-o", os.path.join(d, "out-audio.%(ext)s"), req.url])
    else:
        src = fetch(req.url, d)
        shutil.move(src, os.path.join(d, "out-video" + os.path.splitext(src)[1]))
    return listing(d, job)

@app.get("/file/{job}/{name}")
def file(job: str, name: str):
    p = os.path.join(ROOT, os.path.basename(job), os.path.basename(name))
    if not os.path.exists(p): raise HTTPException(404, "File gayab hai, dobara banao.")
    return FileResponse(p, filename=os.path.basename(name), headers={"Cache-Control": "public, max-age=86400", "Accept-Ranges": "bytes"})


# --- Link unshortener ---
import urllib.request, urllib.error
from urllib.parse import urlparse
SHORTENERS = {"bit.ly","tinyurl.com","t.co","goo.gl","ow.ly","is.gd","buff.ly","cutt.ly","rebrand.ly","shorturl.at","rb.gy","tiny.cc","s.id","bl.ink","lnkd.in","youtu.be","fb.watch","amzn.to","geni.us"}
class UnshortenReq(BaseModel):
    url: str
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
@app.post("/unshorten")
def unshorten(req: UnshortenReq):
    url = req.url.strip()
    if not url.startswith("http"): url = "https://" + url
    chain, cur, opener = [], url, urllib.request.build_opener(_NoRedirect)
    for _ in range(15):
        chain.append(cur)
        try:
            r = opener.open(urllib.request.Request(cur, method="HEAD", headers={"User-Agent": "Mozilla/5.0"}), timeout=10)
            break
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code in (301,302,303,307,308) and loc:
                from urllib.parse import urljoin
                cur = urljoin(cur, loc); continue
            break
        except Exception:
            raise HTTPException(400, "Link khula nahi — sahi link daalo.")
    else:
        chain.append(cur)
    final = chain[-1]; host = urlparse(final).hostname or ""
    warn = []
    if re.fullmatch(r"[\d.]+", host): warn.append("IP address wala link hai — khatarnak ho sakta hai")
    if "xn--" in host: warn.append("Naam nakli jaisa lagta hai (punycode) — dhyan se")
    if "@" in final.split("/")[2]: warn.append("Link mein chhupa address hai")
    if len(chain) > 5: warn.append(f"Bahut zyada redirect ({len(chain)-1}) — shak hai")
    if host in SHORTENERS: warn.append("Aakhir mein bhi short link hai — asli jagah chhupi hai")
    if re.search(r"\.(exe|apk|scr|bat|msi)(\?|$)", final, re.I): warn.append("Program file download hogi — mat kholo agar bharosa nahi")
    if final.startswith("http://"): warn.append("HTTPS nahi hai — surakshit nahi")
    return {"chain": chain, "final": final, "suspicious": bool(warn), "warnings": warn}
