"""Regression tests: SSRF/DNS-rebinding, file access, rate limits, job
ownership, request-size limits, cleanup/concurrency."""
import os, re, socket, time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main

c = TestClient(main.app)


def _dns(monkeypatch, mapping):
    def fake(host, port, *args, **kwargs):
        if host in mapping:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
                    for ip in mapping[host]]
        raise socket.gaierror(f"no fake DNS for {host}")
    monkeypatch.setattr(main.socket, "getaddrinfo", fake)


# --- SSRF / DNS validation -------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://2130706433/admin",          # decimal loopback
    "http://0x7f000001/admin",          # hex loopback
    "http://0177.0.0.1/admin",          # octal loopback
    "http://127.1/admin",               # short loopback
    "http://[::1]/admin",
    "http://[::ffff:127.0.0.1]/admin",  # v4-mapped loopback
    "http://[2002:7f00:1::1]/admin",   # 6to4 embedding loopback
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/",
    "http://172.16.0.5/",
    "http://192.168.1.1/",
    "http://100.64.0.1/",               # CGNAT shared space
    "http://0.0.0.0/",
    "http://localhost./",
    "http://foo.localhost/",
    "http://service.internal/",
    "https://user:pass@public.example/",
    "https://public.example:8080/",     # non-web port
    "https://public.example:22/",
    "ftp://public.example/file",
    "javascript:alert(1)",
])
def test_public_host_rejects_private_and_odd_forms(monkeypatch, url):
    _dns(monkeypatch, {"public.example": ["93.184.216.34"]})
    assert main._public_host(url) is False


def test_public_host_requires_all_addresses_public(monkeypatch):
    _dns(monkeypatch, {"mixed.example": ["93.184.216.34", "10.0.0.1"],
                       "good.example": ["93.184.216.34", "8.8.8.8"]})
    # One private address in the answer = rebinding risk, reject the host.
    assert main._public_host("https://mixed.example/") is False
    assert main._public_host("https://good.example/") is True
    _dns(monkeypatch, {"cafe123.de": ["93.184.216.34"]})
    assert main._public_host("https://cafe123.de/") is True  # not an IP spelling


def test_guard_url_rejects_backslash_and_controls():
    for url in ("https://example.com\\@evil.example/", "https://exa mple.com/",
                "https://example.com/\x01", "https://" + "a" * 2100 + ".example/"):
        with pytest.raises(HTTPException):
            main.guard_url(url)


def test_safe_fetch_blocks_redirect_to_private(monkeypatch):
    _dns(monkeypatch, {"public.example": ["93.184.216.34"]})
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return 302, {"location": "http://169.254.169.254/latest/meta-data/"}, b""

    monkeypatch.setattr(main, "_safe_http_get", fake_get)
    with pytest.raises(HTTPException):
        main._safe_fetch_bytes("https://public.example/start")
    assert calls == ["https://public.example/start"]  # private hop never fetched


def test_safe_fetch_follows_public_redirects(monkeypatch):
    _dns(monkeypatch, {"public.example": ["93.184.216.34"],
                       "other.example": ["8.8.8.8"]})
    responses = iter([
        (302, {"location": "https://other.example/final"}, b""),
        (200, {"content-type": "text/html"}, b"ok"),
    ])
    monkeypatch.setattr(main, "_safe_http_get", lambda url, **k: next(responses))
    assert main._safe_fetch_bytes("https://public.example/start") == b"ok"


def test_unshorten_redirect_to_private_is_not_fetched(monkeypatch):
    _dns(monkeypatch, {"public.example": ["93.184.216.34"]})
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return 302, {"location": "http://127.0.0.1:80/admin"}, b""

    monkeypatch.setattr(main, "_safe_http_get", fake_get)
    r = c.post("/unshorten", json={"url": "https://public.example/abc"})
    assert r.status_code == 200
    data = r.json()
    assert data["blocked"] == "private"
    assert data["reached_final"] is False
    assert calls == ["https://public.example/abc"]


def test_thumbnail_og_image_private_not_fetched(monkeypatch):
    _dns(monkeypatch, {"public.example": ["93.184.216.34"]})
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return 200, {"content-type": "text/html"}, \
            b'<meta property="og:image" content="http://127.0.0.1/secret.jpg">'

    monkeypatch.setattr(main, "_safe_http_get", fake_get)
    monkeypatch.setattr(main, "ytdlp", lambda *a, **k: (_ for _ in ()).throw(
        HTTPException(400, "no thumbnail")))
    r = c.post("/thumbnail", json={"url": "https://public.example/page"})
    assert r.status_code == 400
    # The page-controlled private og:image URL was never fetched.
    assert fetched == ["https://public.example/page"]


# --- Job ownership / file access -------------------------------------------

def test_job_ids_are_128_bit(monkeypatch):
    monkeypatch.setattr(main, "_safe_http_get",
                        lambda url, **k: (200, {"content-type": "text/html"}, b"<html></html>"))
    _dns(monkeypatch, {"public.example": ["93.184.216.34"]})
    r = c.post("/job/unshorten", json={"url": "https://public.example/x"})
    assert r.status_code == 200
    jid = r.json()["job_id"]
    assert re.fullmatch(r"[a-f0-9]{32}", jid)
    for _ in range(50):
        j = c.get(f"/job/{jid}").json()
        if j["status"] != "running":
            break
        time.sleep(0.05)
    assert j["status"] == "done"
    assert "created" not in j
    # Old 48-bit ids are no longer valid capability tokens.
    assert c.get("/job/" + "a" * 12).status_code == 404
    assert c.get("/file/" + "a" * 12 + "/out-x.mp4").status_code == 404


def test_job_validation_is_synchronous():
    assert c.post("/job/download", json={}).status_code == 422
    assert c.post("/job/nope", json={"url": "https://example.com"}).status_code == 404


@pytest.fixture
def job_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ROOT", str(tmp_path))
    job = "b" * 32
    d = tmp_path / job
    d.mkdir()
    (d / "out-clip01.mp4").write_bytes(b"video")
    (d / "out-my clip.mp4").write_bytes(b"video2")
    (d / "source.mp4").write_bytes(b"secret-source")
    (d / "list.txt").write_text("file '/etc/passwd'")
    (d / "b1").mkdir()
    (d / "b1" / "out-1-video.mp4").write_bytes(b"batch")
    os.symlink("/etc/passwd", d / "out-link.mp4")
    return job, d


def test_file_route_serves_only_out_files(job_dir):
    job, _ = job_dir
    r = c.get(f"/file/{job}/out-clip01.mp4")
    assert r.status_code == 200 and r.content == b"video"
    assert "private" in r.headers["cache-control"]
    assert c.get(f"/file/{job}/b1/out-1-video.mp4").status_code == 200
    for name in ("source.mp4", "list.txt", "out-link.mp4", "b1",
                 "../clipkaro.db", "out-clip01.txt", "..%2f..%2fetc%2fpasswd"):
        assert c.get(f"/file/{job}/{name}").status_code == 404, name


def test_listing_filters_symlinks_and_quotes_names(job_dir):
    job, d = job_dir
    files = main.listing(str(d), job)["files"]
    names = {f["name"] for f in files}
    assert names == {"out-clip01.mp4", "out-my clip.mp4", "out-1-video.mp4"}
    quoted = [f["url"] for f in files if f["name"] == "out-my clip.mp4"][0]
    assert quoted.endswith("/out-my%20clip.mp4")


# --- Rate limiting / request size ------------------------------------------

def test_rate_limit_ignores_spoofed_forwarded_for(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("CLIPKARO_TRUST_PROXY", raising=False)
    codes = [c.post("/shorten", json={"url": "https://example.com/x"},
                    headers={"X-Forwarded-For": f"1.2.3.{i}"}).status_code
             for i in range(31)]
    assert codes[:30] == [200] * 30
    assert codes[30] == 429


def test_job_endpoint_counts_as_heavy_for_rate_limit():
    codes = [c.post("/job/download", json={}).status_code for _ in range(13)]
    assert codes[:12] == [422] * 12
    assert codes[12] == 429


def test_speeddata_rate_limited():
    codes = [c.get("/speeddata?mb=1").status_code for _ in range(7)]
    assert codes[:6] == [200] * 6
    assert codes[6] == 429


def test_chunked_body_over_cap_rejected():
    def gen():
        yield b'{"url":"https://example.com/'
        yield b"x" * 70000
        yield b'"}'
    r = c.post("/shorten", content=gen(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_malformed_content_length_is_400_not_500():
    r = c.post("/shorten", content=b"{}",
               headers={"Content-Type": "application/json", "Content-Length": "abc"})
    assert r.status_code in (400, 422)  # never a 500 from int() in middleware


def test_error_responses_carry_cors_and_security_headers():
    r = c.post("/shorten", content=b"x" * 70000,
               headers={"Content-Type": "application/json",
                        "Origin": "https://clipkaro.pages.dev"})
    assert r.status_code == 413
    assert r.headers.get("access-control-allow-origin") == "https://clipkaro.pages.dev"
    assert r.headers.get("x-content-type-options") == "nosniff"


# --- Concurrency / cleanup ---------------------------------------------------

def test_heavy_slot_exhaustion_and_reentrancy(monkeypatch):
    monkeypatch.setattr(main, "_SLOT_TIMEOUT", 0.05)
    assert main._job_sem.acquire(timeout=1)
    try:
        with pytest.raises(HTTPException) as exc:
            with main._heavy_slot():
                pass
        assert exc.value.status_code == 503
    finally:
        main._job_sem.release()
    with main._heavy_slot():
        with main._heavy_slot():  # job wrapper + endpoint must not double-acquire
            pass


def test_job_queue_cap(monkeypatch):
    monkeypatch.setattr(main, "_MAX_PENDING", 0)
    r = c.post("/job/info", json={"url": "https://example.com/x"})
    assert r.status_code == 503


def test_failed_job_removes_its_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "ROOT", str(tmp_path))
    r = c.post("/job/edit", json={"url": "http://127.0.0.1/video", "action": "speed"})
    assert r.status_code == 200
    jid = r.json()["job_id"]
    for _ in range(50):
        j = c.get(f"/job/{jid}").json()
        if j["status"] != "running":
            break
        time.sleep(0.05)
    assert j["status"] == "error"
    assert os.listdir(tmp_path) == []


def test_cleanup_removes_expired_dirs_and_jobs(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "ROOT", str(tmp_path))
    old = tmp_path / ("c" * 32); old.mkdir()
    fresh = tmp_path / ("d" * 32); fresh.mkdir()
    keep = tmp_path / "clipkaro.db"; keep.write_text("db")
    past = time.time() - 7 * 3600
    os.utime(old, (past, past))
    main._jobs["e" * 32] = {"status": "done", "created": past}
    try:
        main._cleanup_expired(force=True)
        assert not old.exists() and fresh.exists() and keep.exists()
        assert "e" * 32 not in main._jobs
    finally:
        main._jobs.pop("e" * 32, None)


def test_shorten_code_length_and_redirect():
    r = c.post("/shorten", json={"url": "https://example.com/some/long/path"})
    assert r.status_code == 200
    code = r.json()["code"]
    assert len(code) == 8
    r2 = c.get(f"/s/{code}", follow_redirects=False)
    assert r2.status_code == 302
    assert r2.headers["location"] == "https://example.com/some/long/path"
    assert c.get("/s/..%2fetc", follow_redirects=False).status_code == 404


def test_health_versions_cached(monkeypatch):
    monkeypatch.setattr(main, "_health_cache", None)
    calls = []

    class R:
        stdout = "1.0\n"
    monkeypatch.setattr(main.subprocess, "run",
                        lambda *a, **k: (calls.append(a), R())[1])
    assert c.get("/health").status_code == 200
    n = len(calls)
    assert c.get("/health").status_code == 200
    assert len(calls) == n  # second call spawns no processes


def test_yt_id_anchored_to_youtube_hosts():
    assert main.yt_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert main.yt_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert main.yt_id("https://notyoutube.com/watch?v=dQw4w9WgXcQ") is None
    assert main.yt_id("https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ") is None


def test_safe_http_get_connects_to_validated_ip(monkeypatch):
    """Pinning proof: resolution says public.example -> 127.0.0.1 (test server),
    and the request must go to that IP with the real Host header."""
    import http.server, ipaddress, threading
    from urllib.parse import urlparse
    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"] = self.headers.get("Host")
            seen["path"] = self.path
            body = b"pinned-ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://public.example:{srv.server_port}/x?y=1"
        monkeypatch.setattr(main, "_resolve_public",
                            lambda u: (urlparse(u), "public.example",
                                       [ipaddress.ip_address("127.0.0.1")]))
        status, headers, body = main._safe_http_get(url, timeout=5)
        assert (status, body) == (200, b"pinned-ok")
        assert seen == {"host": "public.example", "path": "/x?y=1"}
    finally:
        srv.shutdown()


def test_invidious_picker_section_vs_full():
    """Regression: 42-min video, 1080p60 file is 1.7GB. Full download must
    skip it (cap), section download may use it (range-seek, ~19MB)."""
    fmts = [
        {"qualityLabel": "1080p60", "type": "video/mp4; codecs=\"avc1.64002A\"",
         "bitrate": 6590164, "clen": 1693244478, "url": "https://x.googlevideo.com/v"},
        {"qualityLabel": "1080p60", "type": "video/mp4; codecs=\"av01.0.09M.08\"",
         "bitrate": 4129357, "clen": 905545478, "url": "https://x.googlevideo.com/v2"},
        {"qualityLabel": "720p60", "type": "video/mp4; codecs=\"avc1.4D4020\"",
         "bitrate": 3521290, "clen": 950359778, "url": "https://x.googlevideo.com/v3"},
    ]
    assert main._pick_invidious_video(fmts, 1080, section=(60, 85))["clen"] == 1693244478
    full = main._pick_invidious_video(fmts, 1080)
    assert full["clen"] <= 1_024_000_000  # never the 1.7GB file
