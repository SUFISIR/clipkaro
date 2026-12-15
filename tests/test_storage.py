import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
import storage

def test_r2_is_disabled_without_all_credentials(monkeypatch):
    for key in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"):
        monkeypatch.delenv(key, raising=False)
    assert storage.is_configured() is False

def test_r2_requires_every_credential(monkeypatch):
    monkeypatch.setenv("R2_ACCOUNT_ID", "account")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.delenv("R2_BUCKET_NAME", raising=False)
    assert storage.is_configured() is False

class _FakeClient:
    def __init__(self, size_delta=0): self.size_delta = size_delta; self.uploaded = None
    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.uploaded = (path, bucket, key, ExtraArgs)
    def head_object(self, Bucket, Key):
        return {"ContentLength": os.path.getsize(self.uploaded[0]) + self.size_delta}
    def generate_presigned_url(self, op, Params, ExpiresIn):
        assert op == "get_object" and Params["Bucket"] == "bkt"
        return f"https://signed.example/{Params['Key']}?exp={ExpiresIn}"

def _configure(monkeypatch, fake):
    for k, v in {"R2_ACCOUNT_ID": "acct", "R2_ACCESS_KEY_ID": "k",
                 "R2_SECRET_ACCESS_KEY": "s", "R2_BUCKET_NAME": "bkt"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(storage, "_client", lambda: fake)

def test_upload_and_sign_mocked(monkeypatch, tmp_path):
    fake = _FakeClient(); _configure(monkeypatch, fake)
    f = tmp_path / "out-clip01.mp4"; f.write_bytes(b"x" * 1234)
    url = storage.upload_and_sign(str(f), "job123", "out-clip01.mp4")
    assert url.startswith("https://signed.example/jobs/job123/out-clip01.mp4")
    assert fake.uploaded[2] == "jobs/job123/out-clip01.mp4"

def test_upload_size_mismatch_rejected(monkeypatch, tmp_path):
    _configure(monkeypatch, _FakeClient(size_delta=1))
    f = tmp_path / "out-a.mp3"; f.write_bytes(b"y" * 10)
    try:
        storage.upload_and_sign(str(f), "j", "out-a.mp3"); assert False
    except RuntimeError:
        pass
