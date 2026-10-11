import pytest

from lc_coordinator.secret_store import SecretError, SecretProvider


def test_file_and_env(tmp_path, monkeypatch):
    f = tmp_path / "k"
    f.write_text("topsecret\n", encoding="utf-8")
    p = SecretProvider()
    assert p.get(f"file:{f}").reveal() == "topsecret"
    assert p.get(str(f)).reveal() == "topsecret"
    monkeypatch.setenv("LC_X", "envval")
    assert p.get("env:LC_X").reveal() == "envval"


def test_secret_never_printed(tmp_path):
    f = tmp_path / "k"
    f.write_text("topsecret", encoding="utf-8")
    s = SecretProvider().get(str(f))
    for rendered in (str(s), repr(s), f"{s}", "%s" % s):
        assert "topsecret" not in rendered


def test_missing():
    with pytest.raises(SecretError):
        SecretProvider().get("file:/definitely/not/here")
    with pytest.raises(SecretError):
        SecretProvider().get("env:LC_DOES_NOT_EXIST_X")
