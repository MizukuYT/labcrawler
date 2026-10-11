import pytest
from pydantic import ValidationError

from lc_coordinator.config import JobConfig, effective_threads

SPEC_YAML = """
job:
  range:
    from: 0
    to: 500000
  request_timeout_seconds: 20
  max_retries: 4
  global_rate_limit_rps: 20
  stop_on_consecutive_missing: null

servers:
  - name: worker-01
    host: 192.168.10.11
    ssh_port: 22
    ssh_user: downloader
    ssh_key: /run/secrets/worker-01-key
    threads: 8
    storage_path: /data/videos
    min_free_space_gb: 20

  - name: worker-02
    host: 192.168.10.12
    ssh_port: 22
    ssh_user: downloader
    ssh_key: /run/secrets/worker-02-key
    threads: 16
    storage_path: /data/videos
    min_free_space_gb: 50
"""


def load(extra_job="", servers=None):
    base = "job:\n  range: {from: 0, to: 10}\n" + extra_job
    srv = servers if servers is not None else (
        "servers:\n  - {name: a, host: h, ssh_user: u, ssh_key: /run/secrets/k, storage_path: /d}\n")
    return JobConfig.load_yaml(base + srv)


def test_spec_example_loads():
    cfg = JobConfig.load_yaml(SPEC_YAML)
    assert (cfg.job.range.start, cfg.job.range.end) == (0, 500000)
    assert cfg.job.request_timeout_seconds == 20
    assert cfg.job.max_retries == 4
    assert cfg.job.global_rate_limit_rps == 20
    assert cfg.job.stop_on_consecutive_missing is None
    assert [s.name for s in cfg.servers] == ["worker-01", "worker-02"]
    assert effective_threads(cfg.servers[1], cfg.job) == 16
    assert cfg.servers[0].min_free_space_gb == 20


def test_individual_threads_override_global():
    cfg = load("  threads: 4\n", "servers:\n  - {name: a, host: h, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 9}\n"
                                "  - {name: b, host: h2, ssh_user: u, ssh_key: /k, storage_path: /d}\n")
    assert effective_threads(cfg.servers[0], cfg.job) == 9   # индивидуальное приоритетнее
    assert effective_threads(cfg.servers[1], cfg.job) == 4   # глобальное


def test_threads_missing_everywhere_is_error():
    with pytest.raises(ValidationError):
        load()


def test_defaults():
    cfg = load("  threads: 2\n")
    assert cfg.job.stop_on_consecutive_missing is None  # выключено по умолчанию (раздел 10)
    assert cfg.job.chunk_size == 5000
    assert cfg.job.lease_seconds == 30
    assert cfg.job.global_rate_limit_rps == 2
    assert cfg.job.url_template == "http://kinescope.io/{id}"
    assert cfg.servers[0].ssh_port == 22


def test_range_forms():
    for text, exp in [('"[5,10]"', (5, 10)), ("7", (0, 7)), ('"[5,]"', (5, None)), ('""', (0, None))]:
        cfg = JobConfig.load_yaml(f"job:\n  range: {text}\n  threads: 1\nservers: []\n")
        assert (cfg.job.range.start, cfg.job.range.end) == exp


def test_open_range_from_only():
    cfg = JobConfig.load_yaml("job:\n  range: {from: 5}\n  threads: 1\nservers: []\n")
    assert (cfg.job.range.start, cfg.job.range.end) == (5, None)
    cfg = JobConfig.load_yaml("job:\n  threads: 1\nservers: []\n")  # пустое значение
    assert (cfg.job.range.start, cfg.job.range.end) == (0, None)


def test_bad_range():
    with pytest.raises(ValidationError):
        JobConfig.load_yaml("job:\n  range: {from: 9, to: 3}\nservers: []\n")


def test_private_key_in_config_rejected():
    with pytest.raises(ValidationError):
        load("  threads: 1\n", "servers:\n  - name: a\n    host: h\n    ssh_user: u\n    storage_path: /d\n"
                              "    ssh_key: '-----BEGIN OPENSSH PRIVATE KEY-----\\nabc'\n")


@pytest.mark.parametrize("bad", ["ssh_port: 70000", "ssh_port: 0", "min_free_space_gb: -1", "threads: 0",
                                 "storage_path: ''", "name: ''"])
def test_bad_server_fields(bad):
    srv = {"name": "a", "host": "h", "ssh_user": "u", "ssh_key": "/k", "storage_path": "/d", "threads": 1}
    key, val = bad.split(": ", 1)
    import yaml
    srv[key] = yaml.safe_load(val)
    with pytest.raises(ValidationError):
        JobConfig.model_validate({"job": {"range": "5"}, "servers": [srv]})


@pytest.mark.parametrize("bad", ["chunk_size: 0", "request_timeout_seconds: 0", "max_retries: -1",
                                 "global_rate_limit_rps: 0", "lease_seconds: 0", "bogus_field: 1"])
def test_bad_job_fields(bad):
    with pytest.raises(ValidationError):
        load("  threads: 1\n  " + bad + "\n")


def test_duplicate_server_names():
    s = "  - {name: a, host: h, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 1}\n"
    with pytest.raises(ValidationError):
        load("", "servers:\n" + s + s)


def test_stop_conditions_parse():
    cfg = load("  threads: 1\n  stop_on_consecutive_missing: 1000\n  stop_after_seconds: 3600\n"
               "  stop_after_ids: 10000\n  max_id: 999\n")
    j = cfg.job
    assert (j.stop_on_consecutive_missing, j.stop_after_seconds, j.stop_after_ids, j.max_id) == (1000, 3600, 10000, 999)


def test_password_auth_requires_ref_not_value():
    with pytest.raises(ValidationError):
        load("  threads: 1\n", "servers:\n  - {name: a, host: h, ssh_user: u, auth_method: password, "
                              "ssh_password: hunter2, storage_path: /d}\n")
