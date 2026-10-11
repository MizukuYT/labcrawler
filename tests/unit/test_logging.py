import io
import json

from lc_common.logging import configure_logging, get_logger, mask_secrets

PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----"


def make():
    buf = io.StringIO()
    configure_logging("agent", "DEBUG", stream=buf)
    return buf


def lines(buf):
    return [json.loads(x) for x in buf.getvalue().splitlines()]


def test_required_fields_present():
    buf = make()
    get_logger(job_id=1, worker_id=2).info("hello", op="check", result="ok", item_id=77)
    rec = lines(buf)[0]
    for f in ("ts", "level", "component", "job_id", "worker_id", "chunk_id", "item_id",
              "op", "result", "error_code", "message"):
        assert f in rec
    assert rec["job_id"] == 1 and rec["item_id"] == 77 and rec["chunk_id"] is None
    assert rec["component"] == "agent" and rec["level"] == "INFO"
    assert rec["ts"].endswith("+00:00")  # UTC


def test_mask_dict():
    assert mask_secrets({"password": "x", "nested": {"token": "y"}, "ok": 1}) == {
        "password": "***", "nested": {"token": "***"}, "ok": 1}


def test_mask_strings():
    assert mask_secrets("postgresql://u:p@h/db") == "postgresql://u:***@h/db"
    assert PEM.splitlines()[1] not in mask_secrets("key=" + PEM)
    assert "abc" not in mask_secrets("Cookie: session=abc; x=1")
    assert "abc123" not in mask_secrets("Authorization: Bearer abc123")
    assert "hunter2" not in mask_secrets("login password=hunter2 now")


def test_secrets_never_reach_log_output():
    buf = make()
    log = get_logger(job_id=1)
    log.info("connect postgresql://u:topsecret@db/x", password="topsecret", ssh_key=PEM)
    log.error("Bearer sometoken123 rejected", op="auth")
    out = buf.getvalue()
    for leak in ("topsecret", "sometoken123", "b3BlbnNzaC1rZXk"):
        assert leak not in out


def test_non_ascii_message():
    buf = make()
    get_logger().info("Вебинар найден")
    assert "Вебинар найден" in buf.getvalue()
