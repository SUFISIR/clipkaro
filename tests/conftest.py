import os, socket, sys, tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
import main  # noqa: E402
import pytest  # noqa: E402

# Isolate job files / shortlink DB from the real /tmp/clipkaro.
main.ROOT = tempfile.mkdtemp(prefix="clipkaro-test-")

# Hermetic DNS for fixture hosts: some sandboxes resolve everything to
# fake-IP ranges (198.18.0.0/15) that the SSRF guard correctly rejects.
_real_getaddrinfo = socket.getaddrinfo
_FAKE_DNS = {
    "example.com": "93.184.216.34",
    "www.example.com": "93.184.216.34",
    "public.example": "93.184.216.34",
}

def _fake_getaddrinfo(host, port, *args, **kwargs):
    if host in _FAKE_DNS:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_FAKE_DNS[host], port or 0))]
    return _real_getaddrinfo(host, port, *args, **kwargs)

socket.getaddrinfo = _fake_getaddrinfo


@pytest.fixture(autouse=True)
def _clear_rate_buckets():
    main._buckets.clear()
    yield
    main._buckets.clear()
