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
